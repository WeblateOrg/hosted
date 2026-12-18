# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from io import StringIO
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from weblate.billing.models import Billing, BillingEvent, Invoice, Plan
from weblate.billing.views import merge_billings

from wlhosted.integrations.billing_evidence import billing_evidence
from wlhosted.integrations.models import BillingSyncState
from wlhosted.integrations.tests import create_test_user


@override_settings(OFFER_HOSTING=True, PAYMENT_SNAPSHOT_ENABLED=False)
class SubscriptionExportTest(TestCase):
    # Export checks ownership in batches against shared payments.
    databases = {"default", "payments_db"}

    def setUp(self) -> None:
        self.plan = Plan.objects.create(name="Current", slug="current", price=20)
        self.billing = Billing.objects.create(plan=self.plan, customer_name="private")
        self.now = timezone.now()

    def export(self, *ids: int) -> dict:
        output = StringIO()
        call_command("hosted_cutover", "subscriptions", *map(str, ids), stdout=output)
        self.assertNotIn("private", output.getvalue())
        return json.loads(output.getvalue())

    def test_invoice_time_zone(self) -> None:
        for zone in ("UTC", "Europe/Prague"):
            with self.settings(TIME_ZONE=zone):
                self.assertEqual(self.export()["time_zone"], zone)

    def test_renewals_and_plan_change(self) -> None:
        old = Plan.objects.create(name="Legacy", slug="legacy", price=10, public=False)
        first, renewal, yearly = (str(uuid4()) for _ in range(3))
        self.billing.payment = {
            "all": [first, renewal, yearly],
            "recurring": yearly,
            "token": "private",
        }
        self.billing.save()
        log = self.billing.billinglog_set.create
        first_log = log(event=BillingEvent.PAYMENT, summary=f"Billing paid via {first}")
        log(
            event=BillingEvent.PAYMENT,
            details={
                "payment_id": renewal,
                "plan": {"id": old.pk},
                "period": "m",
                "automatic": True,
            },
        )
        log(
            event=BillingEvent.PLAN_CHANGED,
            details={"old_plan": {"id": old.pk}, "new_plan": {"id": self.plan.pk}},
        )
        log(
            event=BillingEvent.PAYMENT,
            details={
                "payment_id": yearly,
                "period": "y",
                "outcome": "received",
                "automatic": False,
                "response": "private",
            },
        )
        for start, end, payment in (
            (date(2024, 3, 1), date(2025, 2, 28), yearly),
            (date(2024, 2, 1), date(2024, 2, 29), renewal),
            (date(2024, 1, 1), date(2024, 1, 31), first),
        ):
            invoice = Invoice.objects.create(
                billing=self.billing,
                start=start,
                end=end,
                payment={"pk": payment, "token": "private"},
                amount=12.5,
                currency=Invoice.CURRENCY_USD,
                ref="INV",
                note="private",
            )
        data = self.export()
        self.assertEqual(data["version"], 1)
        self.assertTrue(timezone.is_aware(datetime.fromisoformat(data["generated_at"])))
        self.assertEqual(data["plans"][str(old.pk)], "legacy")
        (row,) = data["billings"]
        self.assertEqual(row["workspace_id"], str(self.billing.workspace_id))
        self.assertEqual(row["plan_id"], self.plan.pk)
        self.assertEqual(row["plan"], "current")
        self.assertEqual(row["recurring_payment"], yearly)
        self.assertEqual(row["received"], sorted([first, renewal, yearly]))
        self.assertEqual(
            row["references"][first],
            ["billing.all", f"invoice:{invoice.pk}", f"event:{first_log.pk}"],
        )
        self.assertIn("billing.recurring", row["references"][yearly])
        self.assertEqual(
            row["invoices"][0],
            {
                "id": invoice.pk,
                "start": "2024-01-01",
                "end": "2024-01-31",
                "payment": first,
                "amount": 12.5,
                "currency": "USD",
                "ref": "INV",
            },
        )
        self.assertEqual(
            [item["end"] for item in row["invoices"]],
            ["2024-01-31", "2024-02-29", "2025-02-28"],
        )
        events = row["events"]
        self.assertNotIn("plan_id", events[0])
        self.assertEqual(events[1]["period"], "m")
        self.assertTrue(events[1]["automatic"])
        self.assertEqual(events[1]["plan_id"], old.pk)
        self.assertEqual(events[2]["old_plan_id"], old.pk)
        self.assertEqual(events[2]["new_plan_id"], self.plan.pk)
        self.assertEqual(events[3]["period"], "y")
        self.assertNotIn("plan_id", events[3])

    def test_unresolved_evidence(self) -> None:
        Billing.objects.filter(pk=self.billing.pk).update(
            payment={"all": ["private"], "recurring": ["private"]}
        )
        log = self.billing.billinglog_set.create
        missing = log(event=BillingEvent.PAYMENT, details=["private"])
        bad = log(
            event=BillingEvent.PAYMENT,
            details={
                "payment_id": "private",
                "plan": {"id": 987654, "name": "private"},
            },
        )
        for payment in ({"pk": "private"}, {}):
            invoice = Invoice.objects.create(
                billing=self.billing,
                start=date(2023, 1, 1),
                end=date(2023, 1, 31),
                payment=payment,
                amount=10,
            )
        data = self.export()
        (row,) = data["billings"]
        self.assertNotIn("987654", data["plans"])
        self.assertEqual(row["events"][1]["plan_id"], 987654)
        self.assertIsNone(row["recurring_payment"])
        self.assertEqual(row["references"], {})
        self.assertEqual(
            row["invalid_sources"],
            [
                "billing.all",
                "billing.recurring",
                f"event:{bad.pk}",
                f"invoice:{row['invoices'][0]['id']}",
            ],
        )
        self.assertEqual(
            row["unresolved_sources"], [f"event:{missing.pk}", f"invoice:{invoice.pk}"]
        )
        self.assertEqual([item["payment"] for item in row["invoices"]], [None, None])

    def test_structured_attempt_without_receipt(self) -> None:
        payment = str(uuid4())
        event = self.billing.billinglog_set.create(
            event=BillingEvent.PAYMENT_INITIATED,
            summary="Payment initiated via private",
            details={"payment_id": payment, "plan": {"id": "987654"}},
        )
        (row,) = self.export()["billings"]
        self.assertEqual(row["references"], {payment: [f"event:{event.pk}"]})
        self.assertEqual(row["events"][0]["plan_id"], "987654")
        self.assertEqual(row["received"], [])
        self.assertEqual(row["invoices"], [])
        self.assertEqual(row["invalid_sources"], [])

    def test_cancellation_and_later_payment(self) -> None:
        original, attempt, late = (str(uuid4()) for _ in range(3))
        log = self.billing.billinglog_set.create
        log(event=BillingEvent.EMAIL, summary="private")
        log(event=BillingEvent.TERMINATED, timestamp=self.now)
        log(
            event=BillingEvent.DISABLED_RECURRING,
            summary=f"Payment {original} could not be repeated",
            timestamp=self.now - timedelta(days=1),
        )
        log(
            event=BillingEvent.PAYMENT_INITIATED,
            summary=f"Payment initiated via {attempt}",
        )
        log(
            event=BillingEvent.PAYMENT_REJECTED,
            summary=f"Payment rejected via {attempt}",
            details={"reason": "private"},
        )
        log(
            event=BillingEvent.PAYMENT,
            details={"payment_id": late, "review_required": True},
        )
        (row,) = self.export()["billings"]
        self.assertIsNone(row["recurring_payment"])
        self.assertEqual(row["state"], "active")
        self.assertEqual(row["received"], [late])
        self.assertEqual(len(row["references"][attempt]), 2)
        self.assertEqual(row["events"][0]["payment_id"], original)
        self.assertTrue(row["events"][-1]["review_required"])
        self.assertEqual(
            [event["event"] for event in row["events"]],
            [
                "disabled_recurring",
                "terminated",
                "payment_initiated",
                "payment_rejected",
                "payment",
            ],
        )

    def test_transferred_history_after_merges(self) -> None:
        user = create_test_user()
        middle = Billing.objects.create(plan=self.plan, customer_name="private middle")
        target = Billing.objects.create(plan=self.plan, customer_name="private target")
        payment = str(uuid4())
        self.billing.payment = {"all": [payment], "recurring": payment}
        self.billing.save()
        invoice = self.billing.invoice_set.create(
            start=date(2024, 1, 1),
            end=date(2024, 1, 31),
            payment={"pk": payment},
            amount=10,
        )
        receipt = self.billing.billinglog_set.create(
            event=BillingEvent.PAYMENT, details={"payment_id": payment}
        )
        merge_billings(self.billing, middle, user)
        merge_billings(middle, target, user)
        source, intermediate, destination = self.export()["billings"]
        for row in (source, intermediate):
            self.assertEqual(row["references"], {})
            self.assertEqual(row["invoices"], [])
            self.assertEqual(row["events"], [])
        self.assertEqual(destination["recurring_payment"], payment)
        self.assertEqual(destination["received"], [payment])
        self.assertEqual(
            destination["references"][payment],
            [
                "billing.all",
                "billing.recurring",
                f"invoice:{invoice.pk}",
                f"event:{receipt.pk}",
            ],
        )
        self.assertEqual(destination["invoices"][0]["id"], invoice.pk)
        self.assertEqual(
            [
                (event["source_billing_id"], event["target_billing_id"])
                for event in destination["events"]
                if event["event"] == "merged"
            ],
            [(self.billing.pk, middle.pk), (middle.pk, target.pk)],
        )
        self.assertEqual(self.export(target.pk)["billings"], [destination])

    def test_incomplete_merge(self) -> None:
        self.billing.billinglog_set.create(
            event=BillingEvent.MERGED,
            summary="Merged billing 42 into 57",
            details={"source_billing": {"id": True}, "target_billing": "private"},
        )
        (event,) = self.export()["billings"][0]["events"]
        self.assertEqual(event["event"], "merged")
        self.assertNotIn("source_billing_id", event)
        self.assertNotIn("target_billing_id", event)

    def test_scheduled_cancellation(self) -> None:
        payment = str(uuid4())
        self.billing.payment = {"recurring": payment}
        self.billing.save()
        deadline = self.now + timedelta(days=14)
        status = {"planned_disable": deadline}
        self.billing.mark_inactive_recurring(status, now=self.now)
        (pending,) = self.export()["billings"]
        self.assertEqual(pending["recurring_payment"], payment)
        self.assertEqual(
            pending["inactive_recurring_notification"], self.now.isoformat()
        )
        self.assertEqual(pending["inactive_recurring_disable"], deadline.isoformat())
        (scheduled,) = pending["events"]
        self.assertEqual(scheduled["event"], "inactive_recurring_scheduled")
        self.assertEqual(scheduled["planned_disable"], deadline.isoformat())

        self.billing.clear_inactive_recurring_status()
        (cleared,) = self.export()["billings"]
        self.assertEqual(cleared["recurring_payment"], payment)
        self.assertIsNone(cleared["inactive_recurring_notification"])
        self.assertIsNone(cleared["inactive_recurring_disable"])
        self.assertEqual(cleared["events"][-1]["event"], "inactive_recurring_cleared")
        self.assertEqual(cleared["events"][-1]["notification"], self.now.isoformat())
        self.billing.mark_inactive_recurring(status, now=self.now)
        self.billing.disable_inactive_recurring(status)
        (disabled,) = self.export()["billings"]
        self.assertIsNone(disabled["recurring_payment"])
        self.assertIsNone(disabled["inactive_recurring_disable"])
        self.assertEqual(disabled["events"][-1]["event"], "disabled_recurring")
        self.assertEqual(
            disabled["events"][-1]["planned_disable"], deadline.isoformat()
        )

    def test_invalid_cancellation_dates(self) -> None:
        self.billing.billinglog_set.create(
            event=BillingEvent.INACTIVE_RECURRING_CLEARED,
            details={"notification": "private", "planned_disable": "2024-01-01"},
        )
        (event,) = self.export()["billings"][0]["events"]
        self.assertNotIn("notification", event)
        self.assertNotIn("planned_disable", event)

    def test_automatic_termination(self) -> None:
        log = self.billing.billinglog_set.create
        log(event=BillingEvent.REMOVED, summary="Removed project private")
        marker = log(event=BillingEvent.REMOVED, summary="Terminated billing")
        log(event=BillingEvent.PAYMENT, details={"payment_id": str(uuid4())})
        (row,) = self.export()["billings"]
        self.assertEqual(row["state"], "active")
        termination, payment = row["events"]
        self.assertEqual(
            termination,
            {
                "id": marker.pk,
                "event": "automatic_termination",
                "timestamp": marker.timestamp.isoformat(),
            },
        )
        self.assertEqual(payment["event"], "payment")

    def test_empty_recurring_reference(self) -> None:
        self.assertEqual(self.export()["billings"][0]["invalid_sources"], [])
        empty_values: tuple[object, ...] = ("", False, 0, None, [], {})
        for value in empty_values:
            with self.subTest(value=value):
                Billing.objects.filter(pk=self.billing.pk).update(
                    payment={"recurring": value}
                )
                (row,) = self.export()["billings"]
                self.assertIsNone(row["recurring_payment"])
                self.assertEqual(row["invalid_sources"], ["billing.recurring"])
                self.billing.refresh_from_db()
                self.assertEqual(billing_evidence(self.billing)["invalid_sources"], [])

    def test_selection_and_states(self) -> None:
        libre = Billing.objects.create(
            plan=Plan.objects.create(name="Libre", slug="libre")
        )
        trial = Billing.objects.create(
            plan=self.plan, state=Billing.STATE_TRIAL, expiry=self.now
        )
        terminated = Billing.objects.create(
            plan=self.plan, state=Billing.STATE_TERMINATED
        )
        Billing.objects.filter(pk=self.billing.pk).update(
            paid=False,
            expiry=self.now,
            removal=self.now,
            payment_mode=Billing.PaymentMode.EXTERNAL,
        )
        expired, free, trial_row, ended = self.export()["billings"]
        self.assertEqual(expired["payment_mode"], "external")
        self.assertFalse(expired["paid"])
        self.assertEqual(expired["removal"], self.now.isoformat())
        self.assertTrue(free["is_libre"])
        self.assertTrue(free["paid"])
        self.assertEqual(trial_row["state"], "trial")
        self.assertEqual(trial_row["expiry"], self.now.isoformat())
        self.assertEqual(ended["state"], "terminated")
        self.assertIsNone(ended["customer_id"])
        self.assertEqual(ended["invoices"], [])
        self.assertEqual(
            self.export(terminated.pk, libre.pk, libre.pk)["billings"], [free, ended]
        )
        with self.assertRaisesMessage(CommandError, "Unknown billing IDs"):
            self.export(trial.pk, 9999999)

    def test_read_only_and_scaling(self) -> None:
        acknowledged = self.now - timedelta(days=1)
        BillingSyncState.objects.create(
            billing_id=self.billing.pk,
            customer_id=42,
            snapshot_at=self.now,
            acknowledged_at=acknowledged,
            payload={"email": "private"},
        )
        with CaptureQueriesContext(connection) as initial:
            self.export()
        for _ in range(5):
            Invoice.objects.create(
                billing=self.billing,
                start=date(2023, 1, 1),
                end=date(2023, 1, 31),
                amount=1,
            )
            self.billing.billinglog_set.create(event=BillingEvent.PAYMENT)
        other = Billing.objects.create(plan=self.plan)
        BillingSyncState.objects.create(
            billing_id=other.pk, snapshot_at=self.now, acknowledged_at=self.now
        )
        with (
            self.settings(PAYMENT_SNAPSHOT_ENABLED=True),
            patch("wlhosted.integrations.signals.queue_snapshot") as queue,
            patch("wlhosted.integrations.snapshots.fetch_url") as fetch,
            self.captureOnCommitCallbacks(execute=True) as callbacks,
            self.assertNumQueries(len(initial)) as queries,
        ):
            data = self.export()
        self.assertTrue(data["snapshots_enabled"])
        self.assertEqual(callbacks, [])
        queue.assert_not_called()
        fetch.assert_not_called()
        for query in queries:
            self.assertNotRegex(query["sql"], r"\b(INSERT|UPDATE|DELETE)\b")
        row, second = data["billings"]
        self.assertEqual(row["customer_id"], 42)
        self.assertEqual(row["snapshot_at"], self.now.isoformat())
        self.assertEqual(row["acknowledged_at"], acknowledged.isoformat())
        self.assertEqual(second["acknowledged_at"], second["snapshot_at"])
        with (
            patch("wlhosted.integrations.subscriptions.BATCH_SIZE", 1),
            self.assertNumQueries(len(initial) + 3),
        ):
            self.assertEqual(self.export()["billings"], data["billings"])
