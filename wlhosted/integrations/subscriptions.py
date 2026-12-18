# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""Hosted evidence for website subscription reconstruction."""

from __future__ import annotations

import json
from datetime import datetime
from itertools import batched
from typing import TYPE_CHECKING, Any

from django.conf import settings
from django.core.management.base import CommandError
from django.db.models import Prefetch, Q
from django.utils import timezone
from weblate.billing.models import Billing, BillingEvent, BillingLog, Invoice, Plan

from wlhosted.integrations.billing_evidence import (
    billing_references,
    event_payment_reference,
)
from wlhosted.integrations.cutover import billing_state, consistent_read
from wlhosted.integrations.models import BillingSyncState, normalize_payment_pk
from wlhosted.integrations.ownership import excluded_references

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.db.models import QuerySet

BATCH_SIZE = 200
LEGACY_PAYMENT_PREFIXES: dict[int, str] = {
    BillingEvent.PAYMENT_INITIATED: "Payment initiated via ",
    BillingEvent.PAYMENT_REJECTED: "Payment rejected via ",
}
PAYMENT_EVENTS = (
    BillingEvent.PAYMENT,
    BillingEvent.PAYMENT_INITIATED,
    BillingEvent.PAYMENT_REJECTED,
)
RECURRING_EVENTS = (
    BillingEvent.INACTIVE_RECURRING_SCHEDULED,
    BillingEvent.INACTIVE_RECURRING_CLEARED,
    BillingEvent.DISABLED_RECURRING,
)
EVENTS = (
    *PAYMENT_EVENTS,
    *RECURRING_EVENTS,
    BillingEvent.MERGED,
    BillingEvent.PLAN_CHANGED,
    BillingEvent.TERMINATED,
    BillingEvent.CREATED,
    BillingEvent.EXPIRED,
    BillingEvent.UNPAID,
    BillingEvent.LIBRE_APPROVED,
)


def payment_reference(log: BillingLog) -> object:
    if log.event in (BillingEvent.MERGED, BillingEvent.REMOVED):
        return None
    if log.event == BillingEvent.PAYMENT:
        return event_payment_reference(log)
    if isinstance(log.details, dict) and log.details.get("payment_id") is not None:
        return log.details["payment_id"]
    # Extract only identifiers from known legacy summaries.
    prefix = LEGACY_PAYMENT_PREFIXES.get(log.event)
    if prefix and log.summary.startswith(prefix):
        return log.summary.removeprefix(prefix)
    if (
        log.event == BillingEvent.DISABLED_RECURRING
        and log.summary.startswith("Payment ")
        and log.summary.endswith(" could not be repeated")
    ):
        return log.summary.removeprefix("Payment ").removesuffix(
            " could not be repeated"
        )
    return None


def recurring_dates(details: dict) -> dict[str, str]:
    dates = {}
    for key in ("notification", "planned_disable"):
        value = details.get(key)
        if not isinstance(value, str):
            continue
        try:
            timestamp = datetime.fromisoformat(value)
        except ValueError:
            continue
        if timezone.is_aware(timestamp):
            dates[key] = timestamp.isoformat()
    return dates


def event_record(log: BillingLog) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": log.pk,
        "timestamp": log.timestamp.isoformat(),
        "event": BillingEvent(log.event).name.lower(),
    }
    details = log.details if isinstance(log.details, dict) else {}
    if log.event == BillingEvent.REMOVED:
        # Only the final termination marker passes the log query.
        record["event"] = "automatic_termination"
        return record
    if log.event == BillingEvent.MERGED:
        for key in ("source_billing", "target_billing"):
            billing = details.get(key)
            pk = billing.get("id") if isinstance(billing, dict) else None
            if type(pk) is int and pk > 0:
                record[f"{key}_id"] = pk
        return record
    if log.event in RECURRING_EVENTS:
        record.update(recurring_dates(details))
    for key in ("plan", "old_plan", "new_plan"):
        plan = details.get(key)
        plan_id = plan.get("id") if isinstance(plan, dict) else plan
        if type(plan_id) is int or (isinstance(plan_id, str) and plan_id.isdecimal()):
            record[f"{key}_id"] = plan_id
    for key in ("automatic", "review_required"):
        if isinstance(details.get(key), bool):
            record[key] = details[key]
    if details.get("period") in ("m", "q", "b", "y"):
        record["period"] = details["period"]
    if details.get("outcome") in ("initiated", "received", "rejected"):
        record["outcome"] = details["outcome"]
    return record


def billing_record(billing: Billing, sync: BillingSyncState | None) -> dict[str, Any]:
    references, invalid, _ = billing_references(billing, include_empty_recurring=True)
    unresolved = []
    invoices = []
    for invoice in billing.invoice_set.all():
        data = invoice.payment
        pk = normalize_payment_pk(data.get("pk")) if isinstance(data, dict) else None
        if not data:
            unresolved.append(f"invoice:{invoice.pk}")
        invoices.append(
            {
                "id": invoice.pk,
                "start": invoice.start.isoformat(),
                "end": invoice.end.isoformat(),
                "payment": str(pk) if pk else None,
                "ref": invoice.ref,
                "amount": invoice.amount,
                "currency": invoice.get_currency_display(),
            }
        )

    events = []
    received = set()
    for log in billing.billinglog_set.all():
        record = event_record(log)
        source = f"event:{log.pk}"
        value = payment_reference(log)
        if pk := normalize_payment_pk(value):
            record["payment_id"] = str(pk)
            references.setdefault(str(pk), []).append(source)
            if log.event == BillingEvent.PAYMENT:
                received.add(str(pk))
        elif value is not None:
            invalid.append(source)
        elif log.event in PAYMENT_EVENTS:
            unresolved.append(source)
        events.append(record)

    return {
        "id": billing.pk,
        "workspace_id": str(billing.workspace_id),
        "plan_id": billing.plan_id,
        "plan": billing.plan.slug,
        "state": billing_state(billing),
        "payment_mode": billing.payment_mode,
        "paid": billing.paid,
        "expiry": billing.expiry.isoformat() if billing.expiry else None,
        "removal": billing.removal.isoformat() if billing.removal else None,
        "inactive_recurring_notification": billing.inactive_recurring_notification.isoformat()
        if billing.inactive_recurring_notification
        else None,
        "inactive_recurring_disable": billing.inactive_recurring_disable.isoformat()
        if billing.inactive_recurring_disable
        else None,
        "is_libre": billing.is_libre,
        "customer_id": sync.customer_id if sync else None,
        "snapshot_at": sync.snapshot_at.isoformat()
        if sync and sync.snapshot_at
        else None,
        "acknowledged_at": sync.acknowledged_at.isoformat()
        if sync and sync.acknowledged_at
        else None,
        "recurring_payment": next(
            (
                key
                for key, sources in references.items()
                if "billing.recurring" in sources
            ),
            None,
        ),
        "references": references,
        "received": sorted(received),
        "invalid_sources": sorted(set(invalid)),
        "unresolved_sources": sorted(unresolved),
        "invoices": invoices,
        "events": events,
    }


def with_subscription_history(billings: QuerySet[Billing]) -> QuerySet[Billing]:
    return billings.prefetch_related(
        Prefetch(
            "invoice_set",
            queryset=Invoice.objects.order_by("start", "end", "pk"),
        ),
        Prefetch(
            "billinglog_set",
            queryset=BillingLog.objects.filter(
                Q(event__in=EVENTS)
                | Q(event=BillingEvent.REMOVED, summary="Terminated billing")
            ).order_by("timestamp", "pk"),
        ),
    )


def subscription_export(billing_ids: list[int]) -> Iterator[str]:
    """Stream a single JSON document within the Hosted read transaction."""
    with consistent_read():
        generated = timezone.now()
        billings = with_subscription_history(
            Billing.objects.select_related("plan").order_by("pk")
        )
        if billing_ids:
            billings = billings.filter(pk__in=billing_ids)
            missing = set(billing_ids).difference(billings.values_list("pk", flat=True))
            if missing:
                raise CommandError(f"Unknown billing IDs: {sorted(missing)}")
        metadata = {
            "version": 1,
            "time_zone": settings.TIME_ZONE,
            "generated_at": generated.isoformat(),
            "snapshots_enabled": settings.PAYMENT_SNAPSHOT_ENABLED,
            "plans": dict(Plan.objects.values_list("pk", "slug")),
        }
        yield "{"
        for key, value in metadata.items():
            yield f'"{key}": {json.dumps(value, sort_keys=True)},'
        yield '"billings": ['
        separator = ""
        for batch in batched(billings.iterator(chunk_size=BATCH_SIZE), BATCH_SIZE):
            states = BillingSyncState.objects.defer("payload").in_bulk(
                [bill.pk for bill in batch]
            )
            records = [
                billing_record(billing, states.get(billing.pk)) for billing in batch
            ]
            excluded = excluded_references(
                {key for row in records for key in row["references"]}
            )
            for row in records:
                for key in excluded.intersection(row["references"]):
                    row["invalid_sources"].extend(row["references"].pop(key))
                if excluded:
                    row["invalid_sources"] = sorted(set(row["invalid_sources"]))
                    row["received"] = sorted(set(row["received"]) - excluded)
                    if row["recurring_payment"] in excluded:
                        row["recurring_payment"] = None
                    for event in row["events"]:
                        if event.get("payment_id") in excluded:
                            del event["payment_id"]
                    for invoice in row["invoices"]:
                        if invoice["payment"] in excluded:
                            invoice["payment"] = None
                yield separator + json.dumps(row, sort_keys=True, allow_nan=False)
                separator = ","
        yield "]}"
