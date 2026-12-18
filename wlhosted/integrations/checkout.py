# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Per-workspace transfer of commercial checkout authority."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from weblate.billing.models import Billing, BillingEvent, BillingLog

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
from wlhosted.integrations.ownership import (
    Owner,
    billing_alias,
    billing_payments,
    ownership,
    payment_billing_id,
)
from wlhosted.integrations.snapshots import (
    capture,
    deliver,
    queue_snapshot,
)
from wlhosted.integrations.subscriptions import (
    billing_record,
    event_record,
    with_subscription_history,
)
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Customer, Payment

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet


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


def candidate_sources(pk: int) -> set[int]:
    """Discover lock candidates only. Financial decisions require validated logs."""
    ids = BillingLog.objects.filter(
        billing_id=pk, event=BillingEvent.MERGED
    ).values_list("details__source_billing__id", flat=True)
    return {value for value in ids if type(value) is int and 0 < value < 2**31}


def lock_billing_family(pk: int) -> Billing:
    """Lock in core merge order, never adding lower IDs to an existing lock set."""
    for _ in range(3):
        sources = candidate_sources(pk)
        # Rolling back the savepoint releases PostgreSQL row locks before retry.
        with transaction.atomic():
            rows = {
                row.pk: row
                for row in Billing.objects.filter(pk__in=sources | {pk})
                .order_by("pk")
                .select_related("plan")
                .select_for_update(of=("self",))
            }
            if pk not in rows:
                raise Billing.DoesNotExist
            if candidate_sources(pk) == sources:
                return rows[pk]
            transaction.set_rollback(True)
    raise Blocked("merge_history_changed")


def merge_transfers(billing: Billing) -> dict[int, int]:
    """Walk transferred logs backwards, as in website reconstruction."""
    merges = BillingLog.objects.filter(event=BillingEvent.MERGED)
    transfers: dict[int, int] = {}
    for log in merges.filter(billing=billing).order_by("-timestamp", "-pk"):
        event = event_record(log)
        source = event.get("source_billing_id")
        target = event.get("target_billing_id")
        if not source or not target or max(source, target) >= 2**31:
            raise Blocked("invalid_merge_chain")
        if transfers.get(source) == target:
            continue
        if (
            (target != billing.pk and target not in transfers)
            or source == billing.pk
            or source in transfers
        ):
            raise Blocked("invalid_merge_chain")
        transfers[source] = target

    # A source cannot be claimed by two destinations. A transferred
    # destination cannot itself be reserved, even after its logs moved.
    ids = set(transfers) | {billing.pk}
    if (
        merges.exclude(billing=billing)
        .filter(
            Q(details__source_billing__id__in=ids)
            | Q(details__target_billing__id__in=ids)
        )
        .exists()
    ):
        raise Blocked("invalid_merge_chain")
    return transfers


def source_history(
    transfers: dict[int, int], customer: int, references: set[str]
) -> tuple[set[str], set[int]]:
    """Return residual rejections and the sources still requiring proof."""
    sources = set(transfers)
    if not sources:
        return set(), set()
    if (
        CheckoutReservation.objects.filter(pk__in=sources).exists()
        or BillingEntitlementState.objects.filter(pk__in=sources).exists()
    ):
        raise Blocked("merge_conflict")
    missing = sources.copy()
    rejected: set[str] = set()
    rows = Billing.objects.select_related("plan").filter(pk__in=sources).order_by("pk")
    for source in with_subscription_history(rows):
        missing.remove(source.pk)
        record = billing_record(source, None)
        if (
            record["invoices"]
            or record["invalid_sources"]
            or record["unresolved_sources"]
            or source.payment_mode != Billing.PaymentMode.LOCAL
            or source.external_paid_until is not None
        ):
            raise Blocked("source_has_remaining_history")
        if record["references"]:
            rejected.update(rejected_attempts(record))
    deleted: set[int] = set()
    for state in (
        BillingSyncState.objects.select_for_update()
        .filter(pk__in=sources)
        .order_by("pk")
    ):
        if state.association_conflict or state.customer_id not in {None, customer}:
            raise Blocked("merge_conflict")
        if state.pk not in missing or not state.deleted:
            continue
        payload = state.payload
        if (
            not isinstance(payload, dict)
            or type(payload.get("billing")) is not int
            or payload.get("billing") != state.pk
            or payload.get("deleted") is not True
            or payload.get("payment_mode") != "local"
            or payload.get("state") != "terminated"
            or "website_checkout_service" in payload
            or not isinstance(payload.get("payment_ids"), list)
            or any(
                not isinstance(key, str) or key not in references
                for key in payload["payment_ids"]
            )
        ):
            raise Blocked("merge_conflict")
        if state.customer_id == customer:
            deleted.add(state.pk)
    return rejected, missing - proven_sources(transfers, deleted)


def proven_sources(transfers: dict[int, int], evidence: set[int]) -> set[int]:
    """Independent proof also covers intermediate hops on the same path."""
    proven: set[int] = set()
    for source in evidence:
        while source in transfers and source not in proven:
            proven.add(source)
            source = transfers[source]
    return proven


def rejected_attempts(record: dict[str, Any]) -> set[str]:
    """Match the step 05 exception for rejected attempts after termination."""
    expected: dict[str, set[str]] = {}
    for event in record["events"]:
        if (
            record["state"] != "terminated"
            or event["event"] != "payment_rejected"
            or event.get("review_required")
            or event.get("outcome", "rejected") != "rejected"
            or not event.get("payment_id")
        ):
            raise Blocked("source_has_remaining_history")
        expected.setdefault(event["payment_id"], set()).add(f"event:{event['id']}")
    if expected != {key: set(values) for key, values in record["references"].items()}:
        raise Blocked("source_has_remaining_history")
    return set(expected)


def obligation_payments(
    ids: set[int], refs: set[str], customer: int, service: int | None
) -> QuerySet[Payment]:
    tags = [*ids, *map(str, ids)]
    matches = (
        billing_payments(ids)
        | Q(extra__hosted_billing__in=tags)
        | Q(pk__in=refs)
        | Q(repeat_id__in=refs)
    )
    if len(ids) > 1:
        matches |= Q(
            repeat_id__in=Payment.objects.filter(extra__billing__in=tags).values("pk")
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
    matches |= Q(extra__service=service) & (
        unresolved | Q(extra__has_key="hosted_checkout")
    )
    return (
        Payment.objects.select_for_update().filter(matches | ambiguous).order_by("pk")
    )


def obligation_billing(tag: object, ids: set[int]) -> int:
    if billing_alias(tag) in ids:
        raise Blocked("noncanonical_billing_tag")
    pk = payment_billing_id(tag)
    if pk is None or pk not in ids:
        raise Blocked("payer_conflict")
    return pk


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
    transfers = merge_transfers(billing)
    sources = set(transfers)
    rejected, missing = source_history(transfers, customer, refs)
    proven: set[int] = set()
    destination_refs = refs.copy()
    refs.update(rejected)
    ids = sources | {billing.pk}
    service = BillingSyncState.objects.get(pk=billing.pk).service_id
    history = evidence["paid_history"]
    for payment in obligation_payments(ids, refs, customer, service):
        owner = ownership(payment)
        if (
            owner == Owner.WEBSITE
            and str(payment.pk) not in refs
            and payment.customer_id == customer
        ):
            same_billing = payment.extra["hosted_billing"] == billing.pk
            same_service = payment.extra["service"] == service
            if payment.extra["hosted_billing"] not in ids and not same_service:
                continue
            if transferring and same_billing and same_service:
                continue
        if owner != Owner.HOSTED:
            raise Blocked("ownership_conflict")
        tag = obligation_billing(payment.extra.get("billing", billing.pk), ids)
        if payment.customer_id != customer:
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
        if str(payment.pk) in rejected and (
            payment.state not in {Payment.REJECTED, Payment.CANCELLED}
            or payment.invoice
        ):
            raise Blocked("source_has_remaining_history")
        if payment.state == Payment.PROCESSED and str(payment.pk) in destination_refs:
            proven.add(tag)
        refs.discard(str(payment.pk))
        history |= payment.state == Payment.PROCESSED
    if refs:
        raise Blocked("missing_payment")
    if missing - proven_sources(transfers, proven):
        raise Blocked("unverified_merge_source")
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


@dataclass(frozen=True)
class ReleaseCandidate:
    billing: int
    service: int
    customer: int
    workspace: uuid.UUID
    created: datetime
    reserved_at: datetime


def transition(
    action: str, pk: int, service: int, reason: str, *, apply: bool
) -> str | CheckoutReservation:
    with transaction.atomic(), transaction.atomic(using="payments_db"):
        result = prepare_transition(action, pk, service, reason, apply=apply)
    if not isinstance(result, ReleaseCandidate):
        return result

    # No database locks while the website checks its own financial records.
    verify_release(result)
    with transaction.atomic(), transaction.atomic(using="payments_db"):
        current = prepare_transition(action, pk, service, reason, apply=apply)
        if not isinstance(current, ReleaseCandidate):
            # Another release can already be in progress or acknowledged.
            return current
        if current != result:
            raise Blocked("release_state_changed")
        lock = CheckoutReservation.objects.get(pk=pk)
        lock.release_id = uuid.uuid4()
        lock.release_snapshot_at = current.reserved_at
        lock.save()
        audit(lock, "release_requested", reason)
        capture(pk)
    return lock


def prepare_transition(
    action: str, pk: int, service: int, reason: str, *, apply: bool
) -> str | ReleaseCandidate | CheckoutReservation:
    billing = lock_billing_family(pk)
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
        return lock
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
    if (
        not state.snapshot_at
        or state.payload.get("snapshot_at") != state.snapshot_at.isoformat()
    ):
        raise Blocked("stale_association")
    check_obligations(billing, customer)
    if not apply:
        return "would_release"
    return ReleaseCandidate(
        pk, service, customer, billing.workspace_id, lock.created, state.snapshot_at
    )


def verify_release(candidate: ReleaseCandidate) -> None:
    # An older endpoint cannot understand the release envelope. Do not
    # interrupt ordinary administrator synchronization on such deployments.
    status, body = snapshots.post_snapshot(
        {
            "check_checkout_release": {
                "billing": candidate.billing,
                "service_id": candidate.service,
                "customer_id": candidate.customer,
                "workspace_id": str(candidate.workspace),
                "reserved_at": candidate.reserved_at.isoformat(),
            }
        }
    )
    if (
        status != 200
        or body.get("can_release") is not True
        or type(body.get("release_recovery")) is not int
        or body["release_recovery"] != 1
    ):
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
    if billing.plan.slug == "weblate-unlimited" or (
        first and not (billing.is_trial or billing.is_libre or billing.is_terminated)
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


def process_release(lock: CheckoutReservation, *, recover: bool, apply: bool) -> str:
    from wlhosted.integrations.releases import confirmed, release_snapshot  # noqa: PLC0415

    if not lock.release_id:
        raise Blocked("missing_pending_release")
    if not apply:
        return "would_recover" if recover else "release_pending"
    state = BillingSyncState.objects.filter(pk=lock.billing_id).first()
    if not state or (
        not state.deleted and not Billing.objects.filter(pk=lock.billing_id).exists()
    ):
        raise Blocked("missing_release_snapshot")
    return release_snapshot(state, lock, resolve=recover or confirmed(lock.release_id))


@transaction.atomic
def recovery_request(
    pk: int, service: int, reason: str, *, apply: bool
) -> CheckoutReservation:
    lock = CheckoutReservation.objects.select_for_update().filter(pk=pk).first()
    if not lock or lock.service_id != service or not lock.release_id:
        raise Blocked("missing_pending_release")
    if apply:
        audit(lock, "release_recovery_requested", reason)
    return lock


def release_status(pk: int) -> dict[str, object]:
    from wlhosted.integrations.releases import confirmed  # noqa: PLC0415

    lock = CheckoutReservation.objects.filter(pk=pk).first()
    pending = lock.release_id if lock else None
    outcome: str | None
    if pending:
        outcome = "confirmed" if confirmed(pending) else "unknown"
    else:
        latest = (
            CheckoutAudit.objects.filter(
                billing_id=pk,
                action__in=[
                    "reserved",
                    "released",
                    "release_rejected",
                    "release_activated",
                    "release_published",
                ],
            )
            .order_by("-pk")
            .first()
        )
        outcome = (
            latest.action.removeprefix("release_")
            if latest and latest.action != "reserved"
            else None
        )
    return {
        "release_pending": bool(pending),
        "release_outcome": outcome,
        "release_id": str(pending) if pending else None,
    }


def operate(
    action: str, pk: int, service: int, reason: str, *, apply: bool
) -> dict[str, Any]:
    if action == "status":
        billing = Billing.objects.filter(pk=pk).first()
        if billing:
            result = str(authority(billing))
        elif BillingSyncState.objects.filter(pk=pk, deleted=True).exists():
            result = "deleted"
        else:
            raise Billing.DoesNotExist
    else:
        if (
            not reason.strip()
            or pk <= 0
            or (action != "register" and not 0 < service < 2**31)
        ):
            raise Blocked("invalid_arguments")
        if not settings.PAYMENT_SNAPSHOT_ENABLED or not settings.PAYMENT_SECRET:
            raise Blocked("snapshot_required")
        if (
            action not in {"release", "recover"}
            and not settings.PAYMENT_WEBSITE_CHECKOUT_ENABLED
        ):
            raise Blocked("disabled")
        if action == "register":
            result = register(Billing.objects.get(pk=pk), reason, apply=apply)
        elif action == "recover":
            lock = recovery_request(pk, service, reason, apply=apply)
            result = process_release(lock, recover=True, apply=apply)
        else:
            if action == "reserve":
                check_core()
            decision = transition(action, pk, service, reason, apply=apply)
            result = (
                process_release(decision, recover=False, apply=apply)
                if isinstance(decision, CheckoutReservation)
                else decision
            )
    state = BillingSyncState.objects.filter(pk=pk).first()
    return {
        "status": result,
        "billing": pk,
        "service": state.service_id if state else None,
        "customer": state.customer_id if state else None,
        "snapshot_at": str(state.snapshot_at) if state else None,
        "acknowledged_at": str(state.acknowledged_at) if state else None,
        **release_status(pk),
    }
