# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Reconcile one website release generation without guessing its outcome."""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.db import transaction
from django.utils.dateparse import parse_datetime
from weblate.billing.models import Billing

from wlhosted.integrations import snapshots
from wlhosted.integrations.checkout import (
    Blocked,
    audit,
    check_obligations,
    lock_billing_family,
)
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    CheckoutAudit,
    CheckoutReservation,
)
from wlhosted.integrations.snapshots import RetrySnapshot, SnapshotError

if TYPE_CHECKING:
    from uuid import UUID

INVALIDATED = {"rejected", "activated", "published"}


def confirmed(release_id: UUID) -> bool:
    return CheckoutAudit.objects.filter(
        action="release_confirmed", reason=str(release_id)
    ).exists()


def validate_response(
    state: BillingSyncState,
    expected: dict[str, object],
    body: dict[str, object],
    *,
    resolve: bool,
) -> str:
    timestamp = body.get("snapshot_at")
    try:
        accepted_at = parse_datetime(timestamp) if isinstance(timestamp, str) else None
    except ValueError as exc:
        raise SnapshotError("Invalid release timestamp") from exc
    if accepted_at != state.snapshot_at or any(
        type(body.get(k)) is not type(v) or body[k] != v for k, v in expected.items()
    ):
        raise SnapshotError("Invalid release acknowledgement")
    if resolve:
        if set(body) != {*expected, "snapshot_at", "outcome", "invalidated"}:
            raise SnapshotError("Invalid release decision")
        outcome = body.get("outcome")
        if outcome == "released" and body.get("invalidated") is False:
            return "released"
        if (
            isinstance(outcome, str)
            and outcome in INVALIDATED
            and body.get("invalidated") is True
        ):
            return outcome
    elif (
        body.get("released") is True
        and "outcome" not in body
        and "invalidated" not in body
    ):
        return "released"
    raise SnapshotError("Unconfirmed release outcome")


def send_release(
    state: BillingSyncState, lock: CheckoutReservation, *, resolve: bool
) -> str:
    if (
        not lock.release_snapshot_at
        or not lock.release_id
        or not state.snapshot_at
        or state.snapshot_at <= lock.release_snapshot_at
        or state.payload.get("billing") != lock.billing_id
        or state.payload.get("payment_mode") != "local"
        or state.payload.get("deleted") is not state.deleted
        or state.payload.get("website_checkout_service") != lock.service_id
        or state.payload.get("workspace_id") != str(lock.workspace_id)
        or state.payload.get("snapshot_at") != state.snapshot_at.isoformat()
        or state.service_id != lock.service_id
        or state.customer_id != lock.customer_id
        or state.pk != lock.billing_id
    ):
        raise SnapshotError("Invalid release generation")
    snapshot = snapshots.delivery_payload(state, checkout=False)
    expected: dict[str, object] = {
        "billing": state.pk,
        "service_id": lock.service_id,
        "customer_id": lock.customer_id,
        "release_id": str(lock.release_id),
    }
    generation = {
        "workspace_id": str(lock.workspace_id),
        "reserved_at": lock.release_snapshot_at.isoformat(),
    }
    if resolve:
        expected.update(generation)
    else:
        snapshot.pop("website_checkout_service")
    action = "resolve_checkout_release" if resolve else "release_checkout"
    status, body = snapshots.post_snapshot(
        {action: {**expected, **generation, "snapshot": snapshot}}
    )
    if status == 409 and not resolve:
        # A conflict is not proof that a prior request did not commit.
        return send_release(state, lock, resolve=True)
    if status != 200:
        raise RetrySnapshot("Website did not confirm release")
    return validate_response(state, expected, body, resolve=resolve)


def release_snapshot(
    state: BillingSyncState, lock: CheckoutReservation, *, resolve: bool
) -> str:
    try:
        outcome = send_release(state, lock, resolve=resolve)
        return apply_outcome(state, lock, outcome)
    except SnapshotError:
        if not resolve:
            snapshots.queue_snapshot(state.pk)
        raise


def same_generation(
    current: BillingSyncState,
    state: BillingSyncState,
    reservation: CheckoutReservation,
    lock: CheckoutReservation,
) -> bool:
    return (
        reservation.release_id == lock.release_id
        and reservation.release_snapshot_at == lock.release_snapshot_at
        and reservation.created == lock.created
        and reservation.workspace_id == lock.workspace_id
        and current.service_id == reservation.service_id == lock.service_id
        and current.customer_id == reservation.customer_id == lock.customer_id
        and current.snapshot_at == state.snapshot_at
        and current.payload == state.payload
        and not current.association_conflict
    )


@transaction.atomic
def apply_outcome(
    state: BillingSyncState, lock: CheckoutReservation, outcome: str
) -> str:
    try:
        billing = lock_billing_family(state.pk)
    except Billing.DoesNotExist as exc:
        if not state.deleted:
            raise SnapshotError("Missing release billing") from exc
        billing = None
    reservation = (
        CheckoutReservation.objects.select_for_update().filter(pk=state.pk).first()
    )
    current = BillingSyncState.objects.select_for_update().get(pk=state.pk)
    action = "released" if outcome == "released" else f"release_{outcome}"
    if (
        (not reservation or not reservation.release_id)
        and current.acknowledged_at == current.snapshot_at == state.snapshot_at
        and CheckoutAudit.objects.filter(
            billing_id=state.pk, action=action, reason=str(lock.release_id)
        ).exists()
    ):
        return action
    if (
        not reservation
        or not reservation.release_id
        or not same_generation(current, state, reservation, lock)
        or (
            billing
            and (
                billing.workspace_id != lock.workspace_id
                or billing.payment_mode != Billing.PaymentMode.LOCAL
                or billing.external_paid_until is not None
            )
        )
        or BillingEntitlementState.objects.filter(pk=state.pk).exists()
    ):
        raise SnapshotError("Release state changed")
    current.acknowledged_at = current.snapshot_at
    current.save(update_fields=["acknowledged_at"])
    if current.deleted or not billing:
        # A deletion acknowledgement must never reopen commercial operations.
        if not CheckoutAudit.objects.filter(
            billing_id=state.pk, action="release_deleted", reason=str(lock.release_id)
        ).exists():
            audit(reservation, "release_deleted", str(lock.release_id))
        return "release_pending"
    if outcome == "released":
        return finish_release(billing, current, reservation)
    if confirmed(reservation.release_id):
        raise SnapshotError("Conflicting release decisions")
    # The website has permanently fenced this UUID. Keep the reservation.
    audit(reservation, action, str(reservation.release_id))
    reservation.release_id = None
    reservation.release_snapshot_at = None
    reservation.save(update_fields=["release_id", "release_snapshot_at"])
    return action


def finish_release(
    billing: Billing, current: BillingSyncState, reservation: CheckoutReservation
) -> str:
    try:
        with transaction.atomic(using="payments_db"):
            check_obligations(billing, reservation.customer_id)
    except Blocked:
        # The website applied the administrator list. Retain the local lock
        # and retry financial validation without sending a fresh reservation.
        if reservation.release_id and not confirmed(reservation.release_id):
            audit(reservation, "release_confirmed", str(reservation.release_id))
        return "release_confirmed"
    current.payload.pop("website_checkout_service")
    current.save(update_fields=["payload"])
    audit(reservation, "released", str(reservation.release_id))
    reservation.delete()
    return "released"
