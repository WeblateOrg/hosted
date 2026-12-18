# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from datetime import datetime, timedelta

import httpx2
from django.conf import settings
from django.core.signing import dumps
from django.db import IntegrityError, OperationalError, connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from weblate.billing.models import Billing
from weblate.trans.models import Component
from weblate.utils.requests import fetch_url
from weblate.utils.version import VERSION

from wlhosted.integrations.billing_evidence import (
    billing_registration,
    failed_references,
)
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    CheckoutReservation,
    get_billing_owners,
    get_billing_payment_pks,
)
from wlhosted.integrations.ownership import excluded_references

LOGGER = logging.getLogger(__name__)


class SnapshotError(Exception):
    """The website could not confirm the authoritative customer."""


class RetrySnapshot(SnapshotError):
    """Delivery can be retried without capturing a new snapshot."""


class OutstandingPayment(SnapshotError):
    """An earlier payment blocks registration of a new customer."""


def next_timestamp(state: BillingSyncState) -> datetime:
    now = timezone.now()
    for previous in (state.snapshot_at, state.acknowledged_at):
        if previous:
            now = max(now, previous + timedelta(microseconds=1))
    return now


def capture(billing_id: int, *, deleted: bool = False) -> BillingSyncState | None:
    # A concurrent writer can invalidate a repeatable-read transaction, or
    # win the first insert before its row is visible to this transaction.
    attempts = 0
    while True:
        try:
            return capture_once(billing_id, deleted=deleted)
        except (IntegrityError, OperationalError) as exc:
            if getattr(exc.__cause__, "sqlstate", None) not in {"23505", "40001"}:
                raise
            attempts += 1
            if attempts >= 3:
                raise RetrySnapshot("Concurrent Hosted snapshot capture") from exc


def capture_once(billing_id: int, *, deleted: bool = False) -> BillingSyncState | None:
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        billing = (
            Billing.objects.select_for_update(of=("self",))
            .select_related("workspace", "plan")
            .filter(pk=billing_id)
            .first()
        )
        if billing is None:
            state = (
                BillingSyncState.objects.select_for_update()
                .filter(pk=billing_id)
                .first()
            )
            if state and not state.deleted:
                state.snapshot_at = next_timestamp(state)
                state.payload.update(
                    state="terminated",
                    deleted=True,
                    administrators=[],
                    paid=False,
                    snapshot_at=state.snapshot_at.isoformat(),
                )
                state.deleted = True
                state.save(update_fields=["snapshot_at", "payload", "deleted"])
            return state
        state, _ = BillingSyncState.objects.select_for_update().get_or_create(
            pk=billing_id
        )
        now = next_timestamp(state)
        references = get_billing_payment_pks(
            billing, billing.invoice_set.values_list("payment", flat=True)
        )
        ids = {str(pk) for pk in references}
        state.payload = {
            "billing": billing.pk,
            "registration": "existing"
            if state.customer_id
            else billing_registration(billing),
            "deleted": deleted,
            "workspace_id": str(billing.workspace_id),
            "workspace_name": billing.workspace.name.strip()
            or str(billing.workspace_id),
            "customer_name": billing.customer_name,
            "plan": billing.plan.slug,
            "state": "terminated"
            if deleted
            else {
                Billing.STATE_ACTIVE: "active",
                Billing.STATE_TRIAL: "trial",
                Billing.STATE_TERMINATED: "terminated",
            }[billing.state],
            "payment_mode": billing.payment_mode,
            "paid": not deleted and billing.check_payment_status(),
            "version": VERSION,
            "snapshot_at": now.isoformat(),
            "administrators": []
            if deleted
            else sorted(str(user.pk) for user in get_billing_owners(billing)),
            "payment_ids": sorted(ids - excluded_references(ids)),
            "usage": {
                "projects": billing.count_projects,
                "components": Component.objects.filter(
                    project__workspace_id=billing.workspace_id
                ).count(),
                "languages": billing.count_languages,
                "source_strings": billing.count_strings,
                "hosted_strings": billing.count_hosted_strings,
                "hosted_words": billing.hosted_words,
            },
        }
        lock = CheckoutReservation.objects.filter(pk=billing_id).first()
        if lock:
            state.payload["website_checkout_service"] = lock.service_id
        state.deleted = deleted
        state.snapshot_at = now
        state.save()
        return state


def post_snapshot(payload: dict[str, object]) -> tuple[int, dict[str, object]]:
    if not settings.PAYMENT_SECRET:
        raise SnapshotError("Missing PAYMENT_SECRET")
    try:
        response = fetch_url(
            "POST",
            f"{settings.PAYMENT_WEBSITE_URL.rstrip('/')}/api/hosted/",
            data={
                "payload": dumps(
                    payload, key=settings.PAYMENT_SECRET, salt="weblate.hosted"
                )
            },
            timeout=30,
            follow_redirects=False,
            raise_for_status=False,
        )
    except httpx2.RequestError as exc:
        raise RetrySnapshot("Hosted snapshot delivery failed") from exc
    if response.status_code >= 500 or response.status_code in {408, 429}:
        raise RetrySnapshot(f"Website returned HTTP {response.status_code}")
    try:
        body = response.json()
    except ValueError as exc:
        raise SnapshotError("Malformed website response") from exc
    if not isinstance(body, dict):
        raise SnapshotError("Invalid website response")
    return response.status_code, body


def lookup_billings(ids: list[int]) -> dict[str, str]:
    status, body = post_snapshot({"lookup_billings": ids})
    evidence = body.get("evidence")
    if (
        status != 200
        or not isinstance(evidence, dict)
        or set(evidence) != set(map(str, ids))
        or any(
            value not in ("none", "linked", "history", "outstanding", "conflict")
            for value in evidence.values()
        )
    ):
        raise RetrySnapshot("Website could not classify Hosted billings")
    return evidence


def delivery_payload(state: BillingSyncState, *, checkout: bool) -> dict[str, object]:
    payload = state.payload.copy()
    if payload.get("registration") == "checkout":
        payload["registration"] = "create" if checkout else "existing"
    if state.deleted:
        payload["deleted"] = True
        references = set(state.payload["payment_ids"])
        if (
            not state.customer_id
            and state.payload.get("registration") != "existing"
            and references == failed_references(references)
        ):
            payload["registration"] = "if_present"
        else:
            payload["registration"] = "existing"
    return payload


def send_payload(
    state: BillingSyncState, payload: dict[str, object]
) -> tuple[dict[str, object], bool]:
    conflict = False
    status, body = post_snapshot(payload)
    if status == 409:
        if body.get("error") == "payment_unavailable":
            raise RetrySnapshot("Historical payment unavailable")
        conflict = True
        BillingSyncState.objects.filter(
            pk=state.pk, snapshot_at=state.snapshot_at
        ).update(association_conflict=True)
        LOGGER.error("Hosted billing %s association conflict: %s", state.pk, body)
        if (
            body.get("error") == "outstanding_payment"
            and body.get("billing") == state.pk
        ):
            raise OutstandingPayment(f"Billing {state.pk} has an outstanding payment")
        # This conflict is specific to an already linked service, including
        # first registrations whose success acknowledgement was lost.
        conflict_customer = body.get("customer_id")
        if (
            body.get("error") == "payment_customer_conflict"
            and body.get("billing") == state.pk
            and type(conflict_customer) is int
            and conflict_customer > 0
        ):
            status, body = post_snapshot({**payload, "payment_ids": []})
    if status != 200:
        raise SnapshotError(f"Billing {state.pk}: website returned HTTP {status}")
    return body, conflict


def deliver(state: BillingSyncState, *, checkout: bool = False) -> int | None:
    payload = delivery_payload(state, checkout=checkout)
    if not state.deleted and "website_checkout_service" in payload:
        lock = CheckoutReservation.objects.filter(
            pk=state.pk, release_id__isnull=False
        ).first()
        if lock:
            return release_snapshot(state, lock, payload)
    body, conflict = send_payload(state, payload)
    if body.get("deleted") is True:
        if (
            payload.get("registration") != "if_present"
            or body.get("snapshot_at") != payload["snapshot_at"]
            or "customer_id" in body
            or "service_id" in body
        ):
            raise SnapshotError("Invalid Hosted deletion acknowledgement")
        BillingSyncState.objects.filter(
            pk=state.pk,
            deleted=True,
            snapshot_at=state.snapshot_at,
            customer_id__isnull=True,
        ).update(acknowledged_at=state.snapshot_at)
        if BillingSyncState.objects.filter(
            pk=state.pk, customer_id__isnull=False
        ).exists():
            raise SnapshotError("Website could not find the previously linked service")
        return None
    try:
        value = body["snapshot_at"]
        timestamp = parse_datetime(value) if isinstance(value, str) else None
        customer = body["customer_id"]
        service = body["service_id"]
    except (TypeError, ValueError, KeyError) as exc:
        raise SnapshotError("Invalid Hosted snapshot acknowledgement") from exc
    if (
        not timestamp
        or timezone.is_naive(timestamp)
        or state.snapshot_at is None
        or timestamp < state.snapshot_at
        or type(customer) is not int
        or customer <= 0
        or type(service) is not int
        or service <= 0
    ):
        raise SnapshotError("Invalid Hosted snapshot acknowledgement")
    with transaction.atomic():
        current = BillingSyncState.objects.select_for_update().get(pk=state.pk)
        if current.acknowledged_at == timestamp and (
            current.customer_id != customer or current.service_id not in {None, service}
        ):
            raise SnapshotError("Conflicting website acknowledgements")
        if not current.acknowledged_at or timestamp > current.acknowledged_at:
            current.association_conflict = conflict or current.service_id not in {
                None,
                service,
            }
            if not current.service_id:
                current.service_id = service
            current.acknowledged_at = timestamp
            current.customer_id = customer
            current.save(
                update_fields=[
                    "acknowledged_at",
                    "customer_id",
                    "service_id",
                    "association_conflict",
                ]
            )
        if current.customer_id is None:
            raise SnapshotError("Missing acknowledged customer")
        return current.customer_id


def queue_snapshot(billing_id: int | None, using: str | None = None) -> None:
    from wlhosted.integrations.tasks import sync_hosted_billing  # noqa: PLC0415

    if settings.PAYMENT_SNAPSHOT_ENABLED and billing_id:
        transaction.on_commit(
            lambda: sync_hosted_billing.delay(billing_id), using=using, robust=True
        )


def release_snapshot(
    state: BillingSyncState, lock: CheckoutReservation, payload: dict[str, object]
) -> int:
    from wlhosted.integrations.checkout import audit, check_obligations  # noqa: PLC0415

    if not lock.release_snapshot_at or not lock.release_id or not state.snapshot_at:
        raise SnapshotError("Incomplete release")
    snapshot = payload.copy()
    snapshot.pop("website_checkout_service")
    expected = {
        "billing": state.pk,
        "service_id": lock.service_id,
        "customer_id": lock.customer_id,
        "release_id": str(lock.release_id),
    }
    request = {
        **expected,
        "workspace_id": str(lock.workspace_id),
        "reserved_at": lock.release_snapshot_at.isoformat(),
        "snapshot": snapshot,
    }
    status, body = post_snapshot({"release_checkout": request})
    timestamp = body.get("snapshot_at")
    try:
        accepted_at = parse_datetime(timestamp) if isinstance(timestamp, str) else None
    except ValueError as exc:
        raise SnapshotError("Invalid release timestamp") from exc
    if (
        status != 200
        or body.get("released") is not True
        or accepted_at != state.snapshot_at
        or any(
            type(body.get(k)) is not type(v) or body[k] != v
            for k, v in expected.items()
        )
    ):
        raise SnapshotError("Website did not confirm release")
    with transaction.atomic(), transaction.atomic(using="payments_db"):
        billing = Billing.objects.select_for_update().get(pk=state.pk)
        current = BillingSyncState.objects.select_for_update().get(pk=state.pk)
        reservation = (
            CheckoutReservation.objects.select_for_update().filter(pk=state.pk).first()
        )
        if not reservation and current.acknowledged_at == state.snapshot_at:
            return lock.customer_id
        if (
            not reservation
            or reservation.release_id != lock.release_id
            or current.snapshot_at != state.snapshot_at
            or current.deleted
            or current.association_conflict
            or current.service_id != lock.service_id
            or current.customer_id != lock.customer_id
            or billing.workspace_id != lock.workspace_id
            or billing.payment_mode != Billing.PaymentMode.LOCAL
            or BillingEntitlementState.objects.filter(pk=state.pk).exists()
        ):
            raise SnapshotError("Release state changed")
        check_obligations(billing, lock.customer_id)
        current.payload = snapshot
        current.acknowledged_at = current.snapshot_at
        current.save(update_fields=["payload", "acknowledged_at"])
        audit(lock, "released", str(lock.release_id))
        reservation.delete()
    return lock.customer_id
