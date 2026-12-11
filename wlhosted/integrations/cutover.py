# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from weblate.billing.models import Billing, BillingEvent

from wlhosted.integrations.models import (
    BillingSyncState,
    get_billing_owners,
    normalize_payment_pk,
)
from wlhosted.integrations.snapshots import queue_snapshot
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Payment

if TYPE_CHECKING:
    from uuid import UUID


def billing_evidence(billing: Billing) -> dict[str, Any]:
    sources: dict[str, list[str]] = defaultdict(list)
    events: set[str] = set()
    invalid: list[str] = []

    def record(value: object, source: str) -> None:
        if pk := normalize_payment_pk(value):
            sources[str(pk)].append(source)
        else:
            invalid.append(source)

    history = billing.payment
    if isinstance(history, dict):
        payments = history.get("all", [])
        if isinstance(payments, list):
            for value in payments:
                record(value, "billing.all")
        else:
            invalid.append("billing.all")
        if value := history.get("recurring"):
            record(value, "billing.recurring")
    else:
        invalid.append("billing.payment")
    paid_history = False
    for invoice in billing.invoice_set.all():
        paid_history |= invoice.amount > 0
        if invoice.payment:
            record(
                invoice.payment.get("pk")
                if isinstance(invoice.payment, dict)
                else None,
                f"invoice:{invoice.pk}",
            )
    for event in billing.billinglog_set.filter(event=BillingEvent.PAYMENT):
        paid_history = True
        value = (
            event.details.get("payment_id") if isinstance(event.details, dict) else None
        )
        if value is None and event.summary.startswith("Billing paid via "):
            value = event.summary.removeprefix("Billing paid via ")
        if pk := normalize_payment_pk(value):
            events.add(str(pk))
    return {
        "id": billing.pk,
        "references": dict(sources),
        "received": sorted(events),
        "invalid_sources": sorted(set(invalid)),
        "paid_history": paid_history,
    }


def inventory() -> dict[str, Any]:
    # Keep billings, their expected owners and durable acknowledgements at one point in time.
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
        return collect_inventory()


def collect_inventory() -> dict[str, Any]:
    generated = timezone.now()
    rows = []
    states = BillingSyncState.objects.in_bulk()
    for billing in (
        Billing.objects.order_by("pk")
        .prefetch_related("invoice_set")
        .iterator(chunk_size=200)
    ):
        row = billing_evidence(billing)
        row.update(
            administrators=sorted(str(user.pk) for user in get_billing_owners(billing)),
            terminated=billing.state == Billing.STATE_TERMINATED,
            deleted=False,
        )
        rows.append(row)
    present = {row["id"] for row in rows}
    rows.extend(
        {
            "id": state.pk,
            "references": {},
            "received": [],
            "paid_history": False,
            "invalid_sources": [],
            "administrators": [],
            "terminated": True,
            "deleted": True,
        }
        for state in states.values()
        if state.pk not in present
    )
    for row in rows:
        state = states.get(row["id"])
        row.update(
            customer_id=state.customer_id if state else None,
            snapshot_at=state.snapshot_at.isoformat()
            if state and state.snapshot_at
            else None,
            acknowledged_at=state.acknowledged_at.isoformat()
            if state and state.acknowledged_at
            else None,
        )
    states_by_id = {
        Payment.NEW: "new",
        Payment.PENDING: "pending",
        Payment.ACCEPTED: "accepted",
    }
    outstanding = [
        {
            "payment": str(payment.pk),
            "state": states_by_id[payment.state],
            "billing": payment.extra.get("billing"),
            "customer": payment.customer_id,
            "legacy_candidate": payment.customer.user_id > 0
            and not payment.repeat_id
            and not any(
                key in payment.extra for key in ("hosted_purchaser", "hosted_renewal")
            ),
        }
        for payment in Payment.objects.filter(
            customer__origin=get_origin(), state__in=states_by_id
        )
        .select_related("customer")
        .order_by("pk")
    ]
    return {
        "version": 1,
        "generated_at": generated.isoformat(),
        "checkout_paused": settings.PAYMENT_CHECKOUT_PAUSED,
        "snapshots_enabled": settings.PAYMENT_SNAPSHOT_ENABLED,
        "legacy_payment_ids": sorted(map(str, settings.PAYMENT_LEGACY_PAYMENT_IDS)),
        "billings": rows,
        "outstanding": outstanding,
    }


def validate_recovery(
    billing_id: int,
    pk: UUID,
    reviewed_customer: int,
    row: dict[str, Any],
    claims: dict[str, set[int]],
) -> None:
    explicit = {
        pk,
        *(normalize_payment_pk(value) for value in row["references"]),
        *(normalize_payment_pk(value) for value in row["received"]),
    }
    processed = Payment.objects.filter(state=Payment.PROCESSED)
    family = processed.filter(
        Q(pk__in=explicit)
        | Q(extra__billing=billing_id)
        | Q(extra__billing=str(billing_id))
    )
    seen: set[UUID] = set()
    payers = set()
    while relatives := list(
        family.exclude(pk__in=seen).values_list(
            "pk", "repeat_id", "customer_id", "extra"
        )
    ):
        seen.update(item[0] for item in relatives)
        for relative, _, payer, extra in relatives:
            tag = extra.get("billing")
            if claims[str(relative)] - {billing_id} or (
                tag is not None and str(tag) != str(billing_id)
            ):
                raise CommandError(
                    f"Payment {relative} has conflicting billing evidence."
                )
            payers.add(payer)
        family = processed.filter(
            Q(pk__in=[item[1] for item in relatives if item[1]])
            | Q(repeat_id__in=[item[0] for item in relatives])
        )
    associated = (
        BillingSyncState.objects.filter(pk=billing_id)
        .values_list("customer_id", flat=True)
        .first()
    )
    if associated:
        payers.add(associated)
    if (
        not explicit <= seen
        or payers != {reviewed_customer}
        or not Payment.objects.filter(pk=pk, customer__origin=get_origin()).exists()
    ):
        raise CommandError(
            f"Billing {billing_id}: unavailable payment or incompatible payer for {pk}."
        )


@transaction.atomic
def recover(pairs: list[tuple[int, UUID, int]], *, apply: bool) -> list[str]:
    selected = {billing for billing, _, _ in pairs}
    locked = (
        Billing.objects.select_for_update()
        .filter(pk__in=selected)
        .order_by("pk")
        .in_bulk()
    )
    if selected != locked.keys():
        raise CommandError("Reviewed billing no longer exists.")
    claims: dict[str, set[int]] = defaultdict(set)
    evidence = {}
    for billing in Billing.objects.order_by("pk").iterator():
        row = billing_evidence(billing)
        for reference in {*row["references"], *row["received"]}:
            claims[reference].add(billing.pk)
        if billing.pk in selected:
            evidence[billing.pk] = row
    messages = []
    for billing_id, pk, payer in pairs:
        billing = locked[billing_id]
        row = evidence[billing_id]
        reference = str(pk)
        if reference not in row["received"] or row["invalid_sources"]:
            raise CommandError(
                f"Billing {billing_id}: missing or invalid historical evidence for {pk}."
            )
        validate_recovery(billing_id, pk, payer, row, claims)
        if reference in row["references"]:
            messages.append(f"Billing {billing_id}: already recorded {pk}")
            continue
        row["references"][reference] = ["billing.all"]
        if apply:
            billing.payment.setdefault("all", []).append(reference)
            Billing.objects.filter(pk=billing_id).update(payment=billing.payment)
            queue_snapshot(billing_id)
        messages.append(
            f"Billing {billing_id}: {'recorded' if apply else 'would record'} {pk}"
        )
    return messages
