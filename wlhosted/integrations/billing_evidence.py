# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from collections import defaultdict
from typing import Any

from django.db.models import Prefetch
from weblate.billing.models import Billing, BillingEvent, BillingLog

from wlhosted.integrations.models import normalize_payment_pk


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
        "references": dict(sources),
        "received": sorted(events),
        "invalid_sources": sorted(set(invalid)),
        "paid_history": paid_history,
    }


def trial_registration(billing: Billing) -> str:
    """Return the permitted initial registration for this billing."""
    if billing.payment_mode != Billing.PaymentMode.LOCAL or billing.state not in {
        Billing.STATE_TRIAL,
        Billing.STATE_TERMINATED,
    }:
        return "create"
    evidence = billing_evidence(billing)
    if any(evidence[key] for key in ("paid_history", "references", "invalid_sources")):
        return "existing"
    return "checkout"
