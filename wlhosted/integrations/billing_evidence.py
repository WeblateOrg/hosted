# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections import defaultdict
from itertools import batched
from typing import Any

from django.db.models import Prefetch, prefetch_related_objects
from weblate.billing.models import Billing, BillingEvent, BillingLog

from wlhosted.integrations.models import normalize_payment_pk
from wlhosted.integrations.ownership import WEBSITE_MARKERS
from wlhosted.payments.models import Payment


def payment_events() -> Prefetch:
    return Prefetch(
        "billinglog_set",
        queryset=BillingLog.objects.filter(event=BillingEvent.PAYMENT),
        to_attr="payment_events",
    )


def event_payment_reference(event: BillingLog) -> object:
    if isinstance(event.details, dict) and event.details.get("payment_id") is not None:
        return event.details["payment_id"]
    if event.summary.startswith("Billing paid via "):
        return event.summary.removeprefix("Billing paid via ")
    return None


def billing_references(
    billing: Billing,
    *,
    include_empty_recurring: bool = False,
) -> tuple[dict[str, list[str]], list[str], bool]:
    sources: dict[str, list[str]] = defaultdict(list)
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
        if "recurring" in history and (include_empty_recurring or history["recurring"]):
            record(history["recurring"], "billing.recurring")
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
    return dict(sources), invalid, paid_history


def billing_evidence(billing: Billing) -> dict[str, Any]:
    sources, invalid, paid_history = billing_references(billing)
    events: set[str] = set()
    logs = getattr(billing, "payment_events", None)
    if logs is None:
        logs = billing.billinglog_set.filter(event=BillingEvent.PAYMENT)
    for event in logs:
        paid_history = True
        value = event_payment_reference(event)
        if pk := normalize_payment_pk(value):
            events.add(str(pk))
        elif value is not None:
            invalid.append(f"event:{event.pk}")
    return {
        "id": billing.pk,
        "references": sources,
        "received": sorted(events),
        "invalid_sources": sorted(set(invalid)),
        "paid_history": paid_history,
    }


def failed_references(keys: set[str]) -> set[str]:
    """Only final failed attempts can be discounted. Unknown UUIDs still count."""
    return {
        str(pk)
        for batch in batched(sorted(keys), 400)
        for pk in Payment.objects.filter(
            pk__in=batch, state__in=(Payment.REJECTED, Payment.CANCELLED)
        )
        .exclude(WEBSITE_MARKERS)
        .order_by()
        .values_list("pk", flat=True)
    }


def required_references(
    references: dict[str, list[str]], failed: set[str], *, terminated: bool
) -> set[str]:
    """Retain unresolved references and all current renewal pointers."""
    return {
        key
        for key, sources in references.items()
        if key not in failed or (not terminated and "billing.recurring" in sources)
    }


def registration_mode(
    billing: Billing, evidence: dict[str, Any], failed: set[str]
) -> str:
    if evidence["paid_history"] or evidence["invalid_sources"]:
        return "existing"
    if required_references(
        evidence["references"],
        failed,
        terminated=billing.state == Billing.STATE_TERMINATED,
    ):
        return "existing"
    if billing.state == Billing.STATE_ACTIVE and not billing.is_libre:
        return "create"
    return "checkout"


def billing_registration(billing: Billing) -> str:
    """Return the permitted initial registration for this billing."""
    if billing.payment_mode != Billing.PaymentMode.LOCAL:
        return "create"
    evidence = billing_evidence(billing)
    return registration_mode(
        billing, evidence, failed_references(set(evidence["references"]))
    )


def deferred_candidates(billings: list[Billing]) -> list[int]:
    candidates = [
        billing
        for billing in billings
        if billing.state != Billing.STATE_ACTIVE or billing.is_libre
    ]
    prefetch_related_objects(candidates, "invoice_set", payment_events())
    rows = [(billing, billing_evidence(billing)) for billing in candidates]
    failed = failed_references({key for _, row in rows for key in row["references"]})
    return [
        billing.pk
        for billing, row in rows
        if registration_mode(billing, row, failed) == "checkout"
    ]
