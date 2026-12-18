# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Per-workspace transfer of commercial checkout authority."""

from __future__ import annotations

import uuid
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from weblate.billing.models import Billing, BillingEvent

from wlhosted.integrations import snapshots
from wlhosted.integrations.authority import (
    Authority,
    allows_local,
    authority,
    lock_service,
)
from wlhosted.integrations.billing_evidence import billing_evidence
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    CheckoutAudit,
    CheckoutReservation,
    get_billing_owners,
)
from wlhosted.integrations.ownership import Owner, ownership
from wlhosted.integrations.snapshots import (
    SnapshotError,
    capture,
    deliver,
    queue_snapshot,
)
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Customer, Payment


class Blocked(ValueError):
    """Stable operator-facing reason for refusing a transition."""


def check_core() -> None:
    from weblate.billing import models  # noqa: PLC0415

    if (
        getattr(models, "BILLING_POLICY_VERSION", None) != 1
        or getattr(settings, "BILLING_POLICY", None)
        != "wlhosted.integrations.authority"
    ):
        raise Blocked("core_policy_required")


def audit(lock: CheckoutReservation, action: str, reason: str) -> None:
    CheckoutAudit.objects.create(
        billing_id=lock.billing_id,
        service_id=lock.service_id,
        customer_id=lock.customer_id,
        workspace_id=lock.workspace_id,
        action=action,
        reason=reason,
    )


def check_obligations(
    billing: Billing, customer: int, *, transferring: bool = False
) -> bool:
    """Return whether the workspace has no commercial history."""
    evidence = billing_evidence(billing)
    if evidence["invalid_sources"] or (
        isinstance(billing.payment, dict)
        and "recurring" in billing.payment
        and not billing.payment["recurring"]
    ):
        raise Blocked("invalid_evidence")
    refs = set(evidence["references"]) | set(evidence["received"])
    tags = [billing.pk, str(billing.pk)]
    matches = (
        Q(extra__billing__in=tags)
        | Q(extra__hosted_billing__in=tags)
        | Q(pk__in=refs)
        | Q(repeat_id__in=refs)
    )
    unresolved = (
        Q(state__in=[Payment.NEW, Payment.PENDING, Payment.ACCEPTED])
        | Q(extra__hosted_reconciliation_required=True)
        | Q(
            state=Payment.CANCELLED,
            backend__startswith="thepay2-",
            repeat__isnull=False,
            details__has_key="recurring_attempt",
        )
    )
    ambiguous = Q(customer_id=customer) & ~Q(extra__has_key="billing") & unresolved
    service = BillingSyncState.objects.get(pk=billing.pk).service_id
    matches |= Q(extra__service=service) & (
        unresolved | Q(extra__has_key="hosted_checkout")
    )
    history = evidence["paid_history"]
    for payment in (
        Payment.objects.select_for_update().filter(matches | ambiguous).order_by("pk")
    ):
        owner = ownership(payment)
        if (
            owner == Owner.WEBSITE
            and str(payment.pk) not in refs
            and payment.customer_id == customer
        ):
            same_billing = payment.extra["hosted_billing"] == billing.pk
            same_service = payment.extra["service"] == service
            if not same_billing and not same_service:
                continue
            if transferring and same_billing and same_service:
                continue
        if owner != Owner.HOSTED:
            raise Blocked("ownership_conflict")
        if (
            payment.customer_id != customer
            or payment.extra.get("billing", billing.pk) not in tags
        ):
            raise Blocked("payer_conflict")
        if (
            payment.state in {Payment.NEW, Payment.PENDING, Payment.ACCEPTED}
            or payment.extra.get("hosted_reconciliation_required")
            or (
                payment.state == Payment.CANCELLED
                and payment.backend.startswith("thepay2-")
                and payment.repeat_id
                and "recurring_attempt" in payment.details
                and (payment.details.get("response") or {}).get("state")
                not in {
                    "error",
                    "expired",
                    "cancelled",
                    "payment_cancelled",
                    "preauth_cancelled",
                    "preauth_expired",
                }
            )
        ):
            raise Blocked("outstanding_payment")
        refs.discard(str(payment.pk))
        history |= payment.state == Payment.PROCESSED
    if refs:
        raise Blocked("missing_payment")
    return not history


def association(billing: Billing, service: int) -> BillingSyncState:
    state = BillingSyncState.objects.select_for_update().filter(pk=billing.pk).first()
    if (
        not state
        or state.deleted
        or not state.customer_id
        or state.service_id != service
        or state.association_conflict
    ):
        raise Blocked("association_conflict")
    if (
        not state.snapshot_at
        or state.acknowledged_at != state.snapshot_at
        or any(
            state.payload.get(key) != value
            for key, value in {
                "billing": billing.pk,
                "administrators": sorted(
                    str(user.pk) for user in get_billing_owners(billing)
                ),
                "workspace_id": str(billing.workspace_id),
                "plan": billing.plan.slug,
                "state": {
                    Billing.STATE_ACTIVE: "active",
                    Billing.STATE_TRIAL: "trial",
                    Billing.STATE_TERMINATED: "terminated",
                }[billing.state],
                "payment_mode": "local",
                "paid": billing.check_payment_status(),
            }.items()
        )
    ):
        raise Blocked("stale_association")
    if (
        BillingSyncState.objects.filter(service_id=service)
        .exclude(pk=billing.pk)
        .exists()
        or BillingEntitlementState.objects.filter(
            Q(pk=billing.pk) | Q(service_id=service)
        ).exists()
    ):
        raise Blocked("conflicting_service")
    if not Customer.objects.filter(pk=state.customer_id, origin=get_origin()).exists():
        raise Blocked("invalid_customer")
    return state


def existing_reservation(billing: Billing) -> str:
    if authority(billing) != Authority.RESERVED:
        raise Blocked("reservation_conflict")
    return "already_reserved"


@transaction.atomic
@transaction.atomic(using="payments_db")
def transition(action: str, pk: int, service: int, reason: str, *, apply: bool) -> str:
    billing = Billing.objects.select_for_update().get(pk=pk)
    lock = CheckoutReservation.objects.select_for_update().filter(pk=pk).first()
    if lock and (
        lock.service_id != service or lock.workspace_id != billing.workspace_id
    ):
        raise Blocked("reservation_conflict")
    if (
        billing.payment_mode != Billing.PaymentMode.LOCAL
        or billing.external_paid_until is not None
    ):
        raise Blocked("external_billing")
    if action not in {"reserve", "release"}:
        raise Blocked("invalid_action")
    if action == "release" and lock and lock.release_id:
        return "release_pending"
    if action == "reserve" and lock:
        return existing_reservation(billing)
    lock_service(service)
    state = association(billing, service)
    customer = state.customer_id
    if not customer or (lock and lock.customer_id != customer):
        raise Blocked("payer_conflict")
    if action == "release" and not lock:
        if CheckoutAudit.objects.filter(
            billing_id=pk, service_id=service, action="released"
        ).exists():
            return "already_released"
        raise Blocked("missing_reservation")
    if action == "reserve":
        first = check_obligations(billing, customer)
        return reserve(billing, state, reason, first=first, apply=apply)
    if not lock or state.payload.get("website_checkout_service") != service:
        raise Blocked("missing_reservation")
    if apply:
        verify_release(billing, service, state)
    check_obligations(billing, customer)
    if not apply:
        return "would_release"
    lock.release_id = uuid.uuid4()
    lock.release_snapshot_at = state.snapshot_at
    lock.save()
    audit(lock, "release_requested", reason)
    capture(pk)
    return "release_pending"


def verify_release(billing: Billing, service: int, state: BillingSyncState) -> None:
    # An older endpoint cannot understand the release envelope. Do not
    # interrupt ordinary administrator synchronization on such deployments.
    status, body = snapshots.post_snapshot(
        {
            "check_checkout_release": {
                "billing": billing.pk,
                "service_id": service,
                "customer_id": state.customer_id,
                "workspace_id": str(billing.workspace_id),
                "reserved_at": state.payload["snapshot_at"],
            }
        }
    )
    if status != 200 or body.get("can_release") is not True:
        raise Blocked("website_release_unavailable")


def reserve(
    billing: Billing,
    state: BillingSyncState,
    reason: str,
    *,
    first: bool,
    apply: bool,
) -> str:
    pk = billing.pk
    service, customer = state.service_id, state.customer_id
    if not service or not customer:
        raise Blocked("association_conflict")
    if (
        not allows_local(billing)
        or CheckoutReservation.objects.filter(service_id=service).exists()
        or "website_checkout_service" in state.payload
    ):
        raise Blocked("reservation_conflict")
    if (
        billing.plan.slug == "weblate-unlimited"
        or (
            first
            and not (billing.is_trial or billing.is_libre or billing.is_terminated)
        )
        or billing.billinglog_set.filter(
            event=BillingEvent.MERGED, details__source_billing__id=pk
        ).exists()
    ):
        raise Blocked("ineligible_billing")
    if not apply:
        return "would_reserve"
    lock = CheckoutReservation.objects.create(
        billing_id=pk,
        service_id=service,
        customer_id=customer,
        workspace_id=billing.workspace_id,
        reason=reason,
        first_purchase=first,
    )
    audit(lock, "reserved", reason)
    capture(pk)
    queue_snapshot(pk)
    return "reserved"


def register(billing: Billing, reason: str, *, apply: bool) -> str:
    pk = billing.pk
    if (
        not allows_local(billing)
        or BillingSyncState.objects.filter(pk=pk, deleted=True).exists()
    ):
        raise Blocked("ineligible_billing")
    result = "would_register"
    if apply:
        registered = capture(pk)
        if not registered or registered.deleted:
            raise Blocked("missing_billing")
        deliver(registered, checkout=True)
        registered.refresh_from_db()
        if (
            not registered.service_id
            or not registered.customer_id
            or registered.association_conflict
            or registered.snapshot_at != registered.acknowledged_at
        ):
            raise Blocked("association_conflict")
        CheckoutAudit.objects.create(
            billing_id=pk,
            service_id=registered.service_id,
            customer_id=registered.customer_id,
            workspace_id=billing.workspace_id,
            action="registered",
            reason=reason,
        )
        result = "registered"
    return result


def operate(
    action: str, pk: int, service: int, reason: str, *, apply: bool
) -> dict[str, Any]:
    billing = Billing.objects.get(pk=pk)
    if action == "status":
        result = str(authority(billing))
    else:
        if (
            not reason.strip()
            or pk <= 0
            or (action != "register" and not 0 < service < 2**31)
        ):
            raise Blocked("invalid_arguments")
        if not settings.PAYMENT_SNAPSHOT_ENABLED or not settings.PAYMENT_SECRET:
            raise Blocked("snapshot_required")
        if action != "release" and not settings.PAYMENT_WEBSITE_CHECKOUT_ENABLED:
            raise Blocked("disabled")
        if action == "register":
            result = register(billing, reason, apply=apply)
        else:
            if action == "reserve":
                check_core()
            result = transition(action, pk, service, reason, apply=apply)
            if result == "release_pending" and apply:
                deliver(BillingSyncState.objects.get(pk=pk))
                if CheckoutReservation.objects.filter(pk=pk).exists():
                    raise SnapshotError("Release unconfirmed")
                result = "released"
    state = BillingSyncState.objects.filter(pk=pk).first()
    return {
        "status": result,
        "billing": pk,
        "service": state.service_id if state else None,
        "customer": state.customer_id if state else None,
        "snapshot_at": str(state.snapshot_at) if state else None,
        "acknowledged_at": str(state.acknowledged_at) if state else None,
        "release_pending": CheckoutReservation.objects.filter(
            pk=pk, release_id__isnull=False
        ).exists(),
    }
