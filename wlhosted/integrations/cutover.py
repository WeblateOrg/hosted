# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from weblate.billing.models import Billing

from wlhosted.integrations.authority import allows_local
from wlhosted.integrations.billing_evidence import (
    billing_evidence,
    failed_references,
    payment_events,
    required_references,
)
from wlhosted.integrations.models import (
    BillingSyncState,
    get_billing_owners,
    normalize_payment_pk,
)
from wlhosted.integrations.ownership import (
    WEBSITE_MARKERS,
    Owner,
    billing_alias,
    billing_aliases,
    excluded_references,
    ownership,
)
from wlhosted.integrations.snapshots import queue_snapshot
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Payment

if TYPE_CHECKING:
    from collections.abc import Iterator
    from uuid import UUID


@contextmanager
def consistent_read() -> Iterator[None]:
    """Read Hosted billing records and acknowledgements at one point in time."""
    outermost = not connection.in_atomic_block
    with transaction.atomic():
        if outermost and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute(
                    "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
                )
        yield


def inventory() -> dict[str, Any]:
    with consistent_read():
        return collect_inventory()


def billing_state(billing: Billing) -> str:
    return {
        Billing.STATE_ACTIVE: "active",
        Billing.STATE_TRIAL: "trial",
        Billing.STATE_TERMINATED: "terminated",
    }[billing.state]


def collect_inventory() -> dict[str, Any]:
    generated = timezone.now()
    rows = []
    states = BillingSyncState.objects.in_bulk()
    for billing in (
        Billing.objects.select_related("plan")
        .order_by("pk")
        .prefetch_related("invoice_set", payment_events())
        .iterator(chunk_size=200)
    ):
        row = billing_evidence(billing)
        row.update(
            administrators=sorted(str(user.pk) for user in get_billing_owners(billing)),
            state=billing_state(billing),
            active_libre=billing.state == Billing.STATE_ACTIVE and billing.is_libre,
            payment_mode=billing.payment_mode,
            terminated=billing.state == Billing.STATE_TERMINATED,
            deleted=False,
        )
        rows.append(row)
    present = {row["id"] for row in rows}
    rows.extend(
        {
            "id": state.pk,
            "references": {
                key: ["deletion_snapshot"]
                for key in state.payload.get("payment_ids", [])
            },
            "received": [],
            "paid_history": state.payload.get("registration") == "existing"
            and state.customer_id is None,
            "invalid_sources": [],
            "administrators": [],
            "terminated": True,
            "deleted": True,
            "active_libre": False,
            "state": "terminated",
            "payment_mode": state.payload.get("payment_mode"),
        }
        for state in states.values()
        if state.pk not in present
    )
    excluded = excluded_references(
        {
            key
            for row in rows
            for key in (*row["references"], *row["received"])
            if normalize_payment_pk(key)
        }
    )
    for row in rows:
        for key in excluded.intersection(row["references"]):
            row["invalid_sources"].extend(row["references"].pop(key))
        if excluded.intersection(row["received"]):
            row["invalid_sources"].append("payment_event")
            row["received"] = sorted(set(row["received"]) - excluded)
        row["invalid_sources"] = sorted(set(row["invalid_sources"]))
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
            "reconciliation_required": payment.extra.get(
                "hosted_reconciliation_required"
            )
            is True,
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
        if ownership(payment) == Owner.HOSTED
    ]
    legacy_ids = set(map(str, settings.PAYMENT_LEGACY_PAYMENT_IDS))
    legacy_ids -= excluded_references(
        key for key in legacy_ids if normalize_payment_pk(key)
    )
    return {
        "version": 3,
        "generated_at": generated.isoformat(),
        "checkout_paused": settings.PAYMENT_CHECKOUT_PAUSED,
        "snapshots_enabled": settings.PAYMENT_SNAPSHOT_ENABLED,
        "legacy_payment_ids": sorted(legacy_ids),
        "billings": rows,
        "outstanding": outstanding,
    }


def validate_recovery(
    pk: UUID,
    reviewed_customer: int,
    row: dict[str, Any],
    claims: dict[str, set[int]],
    aliases: set[UUID],
) -> None:
    billing_id = row["id"]
    failed = failed_references(set(row["references"]))
    required = required_references(
        row["references"], failed, terminated=row["terminated"]
    )
    explicit = {
        pk,
        *(normalize_payment_pk(value) for value in required),
        *(normalize_payment_pk(value) for value in row["received"]),
    }
    processed = Payment.objects.filter(state=Payment.PROCESSED).exclude(WEBSITE_MARKERS)
    family = processed.filter(
        Q(pk__in=explicit | aliases)
        | Q(extra__billing__in=[billing_id, str(billing_id)])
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
            if billing_alias(tag) == billing_id:
                raise CommandError(f"Payment {relative}: noncanonical_billing_tag")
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
            row["terminated"] = billing.state == Billing.STATE_TERMINATED
            evidence[billing.pk] = row
    aliases = billing_aliases(selected)
    messages = []
    for billing_id, pk, payer in pairs:
        billing = locked[billing_id]
        if not allows_local(billing):
            raise CommandError("Cannot modify a protected billing.")
        row = evidence[billing_id]
        reference = str(pk)
        if reference not in row["received"] or row["invalid_sources"]:
            raise CommandError(
                f"Billing {billing_id}: missing or invalid historical evidence for {pk}."
            )
        validate_recovery(pk, payer, row, claims, aliases.get(billing_id, set()))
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
