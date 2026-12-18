# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import re
from datetime import UTC, datetime

from django.db import transaction
from django.utils import timezone
from weblate.billing.models import (
    Billing,
    BillingEvent,
    Plan,
    get_plan_change_log_details,
)

from wlhosted.integrations.authority import Authority, authority, lock_service
from wlhosted.integrations.checkout import (
    Blocked,
    audit,
    check_obligations,
    lock_billing_family,
)
from wlhosted.integrations.models import (
    BillingEntitlementState,
    CheckoutAudit,
    CheckoutReservation,
)
from wlhosted.integrations.snapshots import queue_snapshot

ENTITLEMENT_SALT = "weblate.hosted.entitlement"
# fromisoformat accepts arbitrary date/time separators and normalizes offset
# minutes above 59. Reject those before storing the original signed snapshot.
PAID_UNTIL = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?"
    r"(?:Z|[+-][0-9]{2}:?[0-5][0-9])"
)
FIELDS = {
    "version",
    "billing",
    "service",
    "subscription",
    "revision",
    "plan",
    "state",
    "paid_until",
}


class EntitlementError(Exception):
    def __init__(
        self, code: str, status: int = 400, revision: int | None = None
    ) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.revision = revision


def validate_entitlement(payload: dict) -> datetime | None:
    if payload.keys() != FIELDS or type(payload["version"]) is not int:
        raise EntitlementError("invalid_payload")
    if payload["version"] != 1:
        raise EntitlementError("unsupported_version")
    for field in ("billing", "service", "subscription", "revision"):
        value = payload[field]
        maximum = 2**31 - 1 if field == "billing" else 2**63 - 1
        if type(value) is not int or not 0 < value <= maximum:
            raise EntitlementError("invalid_payload")
    plan = payload["plan"]
    if not isinstance(plan, str) or not re.fullmatch(r"[-a-zA-Z0-9_]{1,100}", plan):
        raise EntitlementError("invalid_payload")
    if payload["state"] not in ("active", "expired", "terminated"):
        raise EntitlementError("invalid_state")
    until = payload["paid_until"]
    if payload["state"] == "terminated":
        # Core still checks the paid period on terminated billings.
        if until is not None:
            raise EntitlementError("invalid_paid_until")
        return None
    if not isinstance(until, str) or not PAID_UNTIL.fullmatch(until):
        raise EntitlementError("invalid_paid_until")
    try:
        return datetime.fromisoformat(until).astimezone(UTC)
    except (ValueError, OverflowError) as error:
        raise EntitlementError("invalid_paid_until") from error


def update_billing(
    billing: Billing, plan: Plan, state: int, paid_until: datetime | None
) -> None:
    old_plan = billing.plan
    old_state = billing.state
    changes = {
        "plan": plan,
        "state": state,
        "payment_mode": Billing.PaymentMode.EXTERNAL,
        "external_paid_until": paid_until,
    }
    if state == Billing.STATE_TERMINATED:
        changes["removal"] = None
    fields = {
        name for name, value in changes.items() if getattr(billing, name) != value
    }
    for name in fields:
        setattr(billing, name, changes[name])

    # Core calculates grace, trial expiry, removal cancellation and plan limits.
    if fields:
        billing.save(update_fields=fields)
        billing.update_alerts()
    else:
        billing.check_limits()

    if old_plan != plan:
        billing.billinglog_set.create(
            event=BillingEvent.PLAN_CHANGED,
            summary=f"Changed to {plan}",
            details=get_plan_change_log_details(old_plan, plan),
        )
    if old_state != state and state == Billing.STATE_TERMINATED:
        billing.billinglog_set.create(event=BillingEvent.TERMINATED)


def matches_entitlement(
    billing: Billing,
    current: BillingEntitlementState,
    state: int,
    paid_until: datetime | None,
) -> bool:
    if (
        billing.payment_mode != Billing.PaymentMode.EXTERNAL
        or billing.plan.slug != current.payload["plan"]
        or billing.plan.is_free
        or billing.external_paid_until != paid_until
    ):
        return False
    if billing.state == state:
        return True
    # Core can terminate an unpaid billing after the purchased period and
    # grace have elapsed. A replay must not undo a completed removal.
    return (
        state == Billing.STATE_ACTIVE
        and billing.is_terminated
        and not billing.check_payment_status()
        and billing.billinglog_set.filter(
            event=BillingEvent.REMOVED, timestamp__gte=current.applied_at
        ).exists()
    )


def check_reservation(
    billing: Billing,
    current: BillingEntitlementState | None,
    payload: dict,
    paid_until: datetime | None,
) -> CheckoutReservation | None:
    if current is None:
        lock_service(payload["service"])
        if (
            BillingEntitlementState.objects.filter(service_id=payload["service"])
            .exclude(pk=billing.pk)
            .exists()
        ):
            raise EntitlementError("service_conflict", 409)
    lock = CheckoutReservation.objects.select_for_update().filter(pk=billing.pk).first()
    if (
        not lock
        and current is None
        and (
            CheckoutAudit.objects.filter(
                billing_id=billing.pk, action="released"
            ).exists()
            or CheckoutReservation.objects.filter(
                service_id=payload["service"]
            ).exists()
        )
    ):
        raise EntitlementError("service_conflict", 409)
    if lock:
        if (
            lock.service_id != payload["service"]
            or authority(billing) == Authority.INCONSISTENT
        ):
            raise EntitlementError("service_conflict", 409)
        if current is None:
            if (lock.first_purchase or billing.is_trial or billing.is_libre) and (
                payload["state"] != "active"
                or not paid_until
                or paid_until <= timezone.now()
            ):
                raise EntitlementError("invalid_paid_until")
            try:
                with transaction.atomic(using="payments_db"):
                    check_obligations(billing, lock.customer_id, transferring=True)
            except Blocked as exc:
                raise EntitlementError("outstanding_payment", 409) from exc
            audit(lock, "external", f"revision {payload['revision']}")
    return lock


@transaction.atomic
def apply_entitlement(payload: dict) -> str:
    paid_until = validate_entitlement(payload)
    state = (
        Billing.STATE_TERMINATED
        if payload["state"] == "terminated"
        else Billing.STATE_ACTIVE
    )
    # The parent lock also serializes first deliveries before a state row exists.
    try:
        billing = lock_billing_family(payload["billing"])
    except Blocked as error:
        raise EntitlementError("merge_history_changed", 409) from error
    except Billing.DoesNotExist as error:
        raise EntitlementError("unknown_billing", 404) from error
    current = (
        BillingEntitlementState.objects.select_for_update()
        .filter(pk=billing.pk)
        .first()
    )
    lock = check_reservation(billing, current, payload, paid_until)
    if current is not None:
        if payload["revision"] < current.revision:
            raise EntitlementError("stale_revision", 409, current.revision)
        if payload["revision"] == current.revision:
            if current.payload != payload:
                raise EntitlementError("revision_conflict", 409, current.revision)
            if not matches_entitlement(billing, current, state, paid_until):
                raise EntitlementError("entitlement_drift", 409, current.revision)
            if lock:
                queue_snapshot(billing.pk)
            return "unchanged"
        if current.service_id != payload["service"]:
            raise EntitlementError("service_conflict", 409, current.revision)
    else:
        current = BillingEntitlementState(billing_id=billing.pk)

    try:
        plan = Plan.objects.get(slug=payload["plan"])
    except Plan.DoesNotExist as error:
        raise EntitlementError("unknown_plan", 404) from error

    if plan.is_free:
        raise EntitlementError("free_plan")
    update_billing(billing, plan, state, paid_until)
    current.service_id = payload["service"]
    current.subscription_id = payload["subscription"]
    current.revision = payload["revision"]
    current.payload = payload
    current.applied_at = timezone.now()
    # The billing save queues the external snapshot on commit.
    current.save()
    return "applied"
