# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier, Event
from unittest.mock import patch

import httpx2
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.core.signing import loads
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from weblate.billing import models as core
from weblate.billing.models import Billing, Invoice, Plan
from weblate.trans.models import Project

from wlhosted.integrations.authority import Authority, authority, checkout_url
from wlhosted.integrations.checkout import Blocked, operate
from wlhosted.integrations.cutover import inventory
from wlhosted.integrations.entitlements import EntitlementError, apply_entitlement
from wlhosted.integrations.forms import BillingForm
from wlhosted.integrations.models import (
    BillingSyncState,
    CheckoutAudit,
    CheckoutReservation,
    HostedSettlement,
    add_billing_owner,
    handle_received_payment,
)
from wlhosted.integrations.snapshots import (
    RetrySnapshot,
    SnapshotError,
    deliver,
    post_snapshot,
)
from wlhosted.integrations.subscriptions import subscription_export
from wlhosted.integrations.tasks import pending_payments, recurring_payments
from wlhosted.integrations.test_entitlements import snapshot
from wlhosted.integrations.tests import (
    TEST_PAYMENT_SECRET,
    capture_existing,
    captured_at,
    create_test_user,
)
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Customer, Payment

CONFIG = {
    "OFFER_HOSTING": True,
    "PAYMENT_SECRET": TEST_PAYMENT_SECRET,
    "PAYMENT_WEBSITE_CHECKOUT_ENABLED": True,
    "PAYMENT_ENTITLEMENT_ENABLED": True,
    "PAYMENT_SNAPSHOT_ENABLED": True,
    "BILLING_POLICY": "wlhosted.integrations.authority",
    "PAYMENT_WEBSITE_URL": "https://sandbox.example",
}
REASON = "Step 06 sandbox"


def acknowledge(payload: dict) -> tuple[int, dict]:
    return 200, {
        "service_id": 123,
        "customer_id": 5678,
        "snapshot_at": payload["snapshot_at"],
    }


class CheckoutFixture(unittest.TestCase):
    def setup_checkout(self):
        self.enterContext(patch("wlhosted.integrations.tasks.notify_user_change.delay"))
        self.enterContext(patch.object(core, "BILLING_POLICY_VERSION", 1, create=True))
        self.enterContext(
            patch("wlhosted.integrations.tasks.sync_hosted_billing.delay")
        )
        self.post = self.enterContext(
            patch(
                "wlhosted.integrations.snapshots.post_snapshot", side_effect=acknowledge
            )
        )
        self.user = create_test_user()
        self.plan = Plan.objects.create(
            name="40k", slug="40k", price=20, yearly_price=200, public=True
        )
        self.bill = Billing.objects.create(
            plan=self.plan,
            state=Billing.STATE_TRIAL,
            expiry=timezone.now() + timedelta(days=10),
        )
        add_billing_owner(self.bill, self.user)
        self.customer = Customer.objects.create(
            pk=5678, origin=get_origin(), user_id=self.user.pk
        )
        self.run_action("register")

    def run_action(self, action="reserve", *, apply=True):
        return operate(action, self.bill.pk, 123, REASON, apply=apply)["status"]

    def sync(self):
        deliver(BillingSyncState.objects.get(pk=self.bill.pk))

    def form(self):
        return BillingForm(
            self.user,
            data={"billing": self.bill.pk, "period": "m", "plan": self.plan.pk},
        )


@override_settings(**CONFIG)
class CheckoutTest(CheckoutFixture, TestCase):
    databases = "__all__"

    def setUp(self):
        self.setup_checkout()
        self.client.force_login(self.user)

    def test_command(self):
        args = [
            "hosted_checkout",
            "reserve",
            "--billing",
            str(self.bill.pk),
            "--service",
            "123",
            "--reason",
            REASON,
            "--format=json",
        ]
        with (
            self.settings(PAYMENT_WEBSITE_CHECKOUT_ENABLED=False),
            self.assertRaisesMessage(CommandError, "disabled"),
        ):
            call_command(*args, stdout=StringIO())
        with (
            self.settings(BILLING_POLICY=None),
            self.assertRaisesMessage(CommandError, "core_policy_required"),
        ):
            call_command(*args, stdout=StringIO())
        out = StringIO()
        call_command(*args, stdout=out)
        self.assertEqual(json.loads(out.getvalue())["status"], "would_reserve")
        self.assertFalse(CheckoutReservation.objects.exists())
        before = Billing.objects.values().get()
        out = StringIO()
        call_command(*args, "--apply", stdout=out)
        self.assertEqual(json.loads(out.getvalue())["status"], "reserved")
        self.assertEqual(before, Billing.objects.values().get())
        self.sync()
        self.assertEqual(self.run_action(), "already_reserved")
        self.assertEqual(CheckoutAudit.objects.filter(action="reserved").count(), 1)
        with self.settings(
            PAYMENT_WEBSITE_CHECKOUT_ENABLED=False, PAYMENT_SNAPSHOT_ENABLED=False
        ):
            self.assertEqual(authority(self.bill), Authority.RESERVED)
            self.assertFalse(self.form().is_valid())
            self.assertIsNone(checkout_url(self.bill, self.user))

    def test_association(self):
        for changes in (
            {"service_id": None},
            {"service_id": 321},
            {"deleted": True},
            {"customer_id": None},
            {"association_conflict": True},
            {"acknowledged_at": None},
        ):
            with self.subTest(changes=changes):
                state = BillingSyncState.objects.get()
                BillingSyncState.objects.update(**changes)
                with self.assertRaises(Blocked):
                    self.run_action()
                state.save()
        BillingSyncState.objects.create(pk=self.bill.pk + 1, service_id=123)
        with self.assertRaisesMessage(Blocked, "conflicting_service"):
            self.run_action()

    def test_signed_snapshot_and_navigation(self):
        self.assertEqual(self.post.call_args.args[0]["registration"], "create")
        previous = BillingSyncState.objects.get()
        self.assertNotIn("website_checkout_service", previous.payload)
        self.run_action()
        state = BillingSyncState.objects.get()
        self.assertGreater(captured_at(state), captured_at(previous))
        self.assertEqual(authority(self.bill), Authority.RESERVED)
        self.assertIsNone(checkout_url(self.bill, self.user))
        with (
            patch(
                "wlhosted.integrations.snapshots.post_snapshot",
                side_effect=RetrySnapshot,
            ),
            self.assertRaises(RetrySnapshot),
        ):
            deliver(state)
        self.sync()
        page = reverse("create-billing")
        response = self.client.get(page, {"billing": self.bill.pk})
        self.assertContains(
            response, f"https://sandbox.example/en/subscription/hosted/{self.bill.pk}/"
        )
        self.assertNotContains(response, "billing-buttons")
        self.user.team_memberships.filter(
            group__defining_workspace=self.bill.workspace
        ).delete()
        self.assertIsNone(checkout_url(self.bill, self.user))
        newer = capture_existing(self.bill.pk)
        self.assertEqual(newer.payload["administrators"], [])
        self.assertEqual(newer.payload["website_checkout_service"], 123)
        self.assertEqual(
            self.client.get(page, {"billing": self.bill.pk}).status_code, 200
        )
        self.assertNotContains(
            self.client.get(page, {"billing": self.bill.pk}), "sandbox.example"
        )

    def test_invalid_snapshot_order(self):
        self.run_action()
        BillingSyncState.objects.update(snapshot_at=None)
        self.assertEqual(authority(self.bill), Authority.INCONSISTENT)
        BillingSyncState.objects.update(snapshot_at=timezone.now() - timedelta(days=1))
        self.assertEqual(authority(self.bill), Authority.INCONSISTENT)

    def test_wire_payload(self):
        self.run_action()
        state = BillingSyncState.objects.get()
        with patch("wlhosted.integrations.snapshots.fetch_url") as fetch:
            fetch.return_value = httpx2.Response(
                200, json=acknowledge(state.payload)[1]
            )
            post_snapshot(state.payload)
            self.assertEqual(
                fetch.call_args.args[1], "https://sandbox.example/api/hosted/"
            )
            data = loads(
                fetch.call_args.kwargs["data"]["payload"],
                key=TEST_PAYMENT_SECRET,
                salt="weblate.hosted",
            )
        self.assertEqual(data["website_checkout_service"], 123)
        self.assertEqual(data["billing"], self.bill.pk)
        self.assertEqual(data["payment_mode"], "local")

    def test_terminated(self):
        self.bill.state = Billing.STATE_TERMINATED
        self.bill.save()
        self.run_action("register")
        self.run_action()
        self.sync()
        self.assertEqual(apply_entitlement(snapshot(self.bill)), "applied")

    def test_unsupported_release(self):
        self.run_action()
        self.sync()
        self.post.side_effect = None
        self.post.return_value = (400, {})
        with self.assertRaisesMessage(Blocked, "website_release_unavailable"):
            self.run_action("release")
        self.assertEqual(authority(self.bill), Authority.RESERVED)
        self.assertIsNone(CheckoutReservation.objects.get().release_id)

    def test_release(self):
        self.run_action()
        self.sync()
        self.assertEqual(self.run_action("release", apply=False), "would_release")
        self.post.side_effect = lambda _payload: (
            (200, {"can_release": True})
            if "check_checkout_release" in _payload
            else (
                200,
                {"service_id": 123, "customer_id": 5678},
            )
        )
        with self.assertRaises(SnapshotError):
            self.run_action("release")
        lock = CheckoutReservation.objects.get()
        self.assertIsNotNone(lock.release_id)
        self.assertFalse(self.form().is_valid())
        with self.assertRaises(EntitlementError):
            apply_entitlement(snapshot(self.bill))

        def confirm(payload):
            data = payload["release_checkout"]
            self.assertEqual(data["release_id"], str(lock.release_id))
            self.assertNotIn("website_checkout_service", data["snapshot"])
            return 200, {
                **data,
                "released": True,
                "snapshot_at": data["snapshot"]["snapshot_at"],
            }

        self.post.side_effect = lambda payload: (
            200,
            {**confirm(payload)[1], "snapshot_at": "2026-02-31T12:00:00Z"},
        )
        with self.assertRaises(SnapshotError):
            self.run_action("release")
        self.post.side_effect = confirm
        self.assertEqual(self.run_action("release"), "released")
        self.assertEqual(self.run_action("release"), "already_released")
        with self.assertRaises(EntitlementError):
            apply_entitlement(snapshot(self.bill))
        self.assertTrue(self.form().is_valid())
        self.assertNotIn(
            "website_checkout_service", BillingSyncState.objects.get().payload
        )

    def test_other_workspace_checkout(self):
        draft = Payment.objects.create(
            customer=self.customer,
            state=Payment.PENDING,
            amount=20,
            extra={
                "hosted_checkout": True,
                "hosted_billing": self.bill.pk + 1,
                "service": 124,
                "subscription": "hosted:40k-m",
            },
        )
        for key, value in (
            ("service", 123),
            ("hosted_billing", self.bill.pk),
            ("hosted_checkout", 1),
        ):
            Payment.objects.filter(pk=draft.pk).update(
                extra={**draft.extra, key: value}
            )
            with self.assertRaisesMessage(Blocked, "ownership_conflict"):
                self.run_action()
        Payment.objects.filter(pk=draft.pk).update(extra=draft.extra)
        self.run_action()
        self.sync()
        self.assertEqual(apply_entitlement(snapshot(self.bill)), "applied")

    def test_browser_settlement_race(self):
        form = self.form()
        self.assertTrue(form.is_valid())
        payment = form.create_payment(self.user)
        Payment.objects.update(state=Payment.ACCEPTED)
        with patch(
            "wlhosted.integrations.views.handle_received_payment",
            side_effect=lambda _payment: pending_payments(),
        ):
            response = self.client.get(
                reverse("create-billing"), {"payment": str(payment.pk)}
            )
        self.assertIn(
            "now active", str(next(iter(get_messages(response.wsgi_request))))
        )
        Payment.objects.update(state=Payment.ACCEPTED)
        with patch(
            "wlhosted.integrations.views.handle_received_payment",
            side_effect=lambda _payment: Payment.objects.all().delete(),
        ):
            response = self.client.get(
                reverse("create-billing"), {"payment": str(payment.pk)}
            )
        self.assertRedirects(
            response, reverse("create-billing"), fetch_redirect_response=False
        )

    def test_first_purchase(self):
        self.run_action()
        self.sync()
        payload = snapshot(self.bill)
        before = Billing.objects.values().get()
        for changes in (
            {"service": 5678},
            {"state": "terminated", "paid_until": None},
            {"state": "expired"},
        ):
            with self.assertRaises(EntitlementError):
                apply_entitlement({**payload, **changes})
            self.assertEqual(before, Billing.objects.values().get())
        Payment.objects.create(
            customer=self.customer,
            state=Payment.PROCESSED,
            amount=20,
            extra={
                "hosted_checkout": True,
                "hosted_billing": self.bill.pk,
                "service": 123,
                "subscription": "hosted:40k-m",
            },
        )
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.assertEqual(apply_entitlement(payload), "applied")
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(apply_entitlement(payload), "unchanged")
        self.bill.refresh_from_db()
        self.assertEqual(authority(self.bill), Authority.EXTERNAL)
        state = capture_existing(self.bill.pk)
        self.assertEqual(state.payload["payment_mode"], "external")
        self.assertEqual(state.payload["website_checkout_service"], 123)
        deliver(state)
        self.assertIsNotNone(checkout_url(self.bill, self.user))
        with self.assertRaises(Blocked):
            self.run_action("release")

    def test_libre(self):
        self.bill.plan = Plan.objects.create(
            name="Libre", slug="libre", price=0, yearly_price=0
        )
        self.bill.state = Billing.STATE_ACTIVE
        self.bill.save()
        self.run_action("register")
        self.run_action()
        self.sync()
        self.bill.refresh_from_db()
        self.assertTrue(self.bill.is_libre)
        self.assertTrue(self.bill.check_payment_status())
        self.assertEqual(apply_entitlement(snapshot(self.bill)), "applied")
        self.bill.refresh_from_db()
        self.assertFalse(self.bill.is_libre)
        self.assertTrue(self.bill.paid)

    def test_existing_purchase(self):
        payment = Payment.objects.create(
            customer=self.customer,
            state=Payment.PROCESSED,
            amount=20,
            extra={"billing": self.bill.pk, "period": "m"},
            recurring="m",
        )
        self.bill.state = Billing.STATE_ACTIVE
        self.bill.payment = {"all": [str(payment.pk)], "recurring": str(payment.pk)}
        self.bill.save()
        end = timezone.now().date()
        Invoice.objects.create(
            billing=self.bill,
            start=end - timedelta(days=30),
            end=end,
            amount=20,
            payment={"pk": str(payment.pk)},
        )
        self.run_action("register")
        self.run_action()
        self.sync()
        recurring_payments()
        self.assertFalse(payment.repeat_payment(billing=self.bill.pk))
        self.assertEqual(Payment.objects.count(), 1)
        apply_entitlement(snapshot(self.bill))
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.payment["recurring"], str(payment.pk))
        self.assertEqual(Invoice.objects.get().end, end)

    def test_outstanding_and_late_receipt(self):
        form = self.form()
        self.assertTrue(form.is_valid())
        payment = form.create_payment(self.user)
        for state in (Payment.NEW, Payment.PENDING, Payment.ACCEPTED):
            Payment.objects.update(state=state)
            with self.assertRaisesMessage(Blocked, "outstanding_payment"):
                self.run_action()
        Payment.objects.update(state=Payment.CANCELLED)
        self.run_action()
        self.sync()
        with self.assertRaises(ValidationError):
            form.create_payment(self.user)
        Payment.objects.update(state=Payment.ACCEPTED)
        pending_payments()
        response = self.client.get(
            reverse("create-billing"), {"payment": str(payment.pk)}
        )
        self.assertEqual(response.status_code, 302)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertTrue(inventory()["outstanding"][0]["reconciliation_required"])
        self.assertFalse(Invoice.objects.exists())
        with self.assertRaises(EntitlementError):
            apply_entitlement(snapshot(self.bill))

    def test_ownership(self):
        for metadata in (
            {"subscription": "hosted:40k-m"},
            {"subscription": 456},
            {"subscription_upgrade": 456, "package": "hosted:160k-m"},
            {"billing": self.bill.pk},
            {"hosted_checkout": 1},
        ):
            extra = {
                "hosted_checkout": True,
                "hosted_billing": self.bill.pk,
                "service": 123,
                **metadata,
            }
            for state in (Payment.ACCEPTED, Payment.REJECTED):
                payment = Payment.objects.create(
                    customer=self.customer, state=state, amount=20, extra=extra
                )
                self.assertIsNone(handle_received_payment(payment))
                self.client.get(reverse("create-billing"), {"payment": str(payment.pk)})
                pending_payments()
                payment.refresh_from_db()
                self.assertEqual(payment.extra, extra)
                self.assertEqual(payment.state, state)
        self.assertFalse(Invoice.objects.exists())
        self.assertEqual(inventory()["outstanding"], [])
        self.bill.payment = {"all": [str(payment.pk)], "recurring": str(payment.pk)}
        self.bill.save()
        self.assertEqual(capture_existing(self.bill.pk).payload["payment_ids"], [])
        row = json.loads("".join(subscription_export([])))["billings"][0]
        self.assertEqual(row["references"], {})
        self.assertTrue(row["invalid_sources"])

    def test_settlement_retry(self):
        form = self.form()
        self.assertTrue(form.is_valid())
        payment = form.create_payment(self.user)
        Payment.objects.update(state=Payment.ACCEPTED)
        pending_payments()
        Payment.objects.update(state=Payment.ACCEPTED)
        pending_payments()
        self.assertEqual(Invoice.objects.count(), 1)
        self.assertEqual(HostedSettlement.objects.get().pk, payment.pk)
        self.assertEqual(Payment.objects.get().state, Payment.PROCESSED)


@override_settings(**CONFIG)
class ConcurrentCheckoutTest(CheckoutFixture, TransactionTestCase):
    databases = "__all__"

    def test_concurrent_service_claims(self):
        self.setup_checkout()
        other = Billing.objects.create(plan=self.plan)
        payload = snapshot(other)
        barrier = Barrier(2)

        def claim(reserve: bool):
            try:
                barrier.wait(timeout=10)
                if reserve:
                    return self.run_action()
                return apply_entitlement(payload)
            except (Blocked, EntitlementError):
                return "blocked"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(claim, [True, False], timeout=30))
        self.assertEqual(outcomes.count("blocked"), 1)

    def test_checkout_reservation(self):
        self.setup_checkout()
        form = self.form()
        self.assertTrue(form.is_valid())
        barrier = Barrier(2)

        def run(reserve: bool):
            try:
                barrier.wait(timeout=10)
                if reserve:
                    return self.run_action()
                form.create_payment(self.user)
            except (Blocked, ValidationError):
                return "blocked"
            finally:
                connections.close_all()
            return "created"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(run, [True, False], timeout=30))
        self.assertEqual(outcomes.count("blocked"), 1)
        self.assertEqual(
            Payment.objects.count() + CheckoutReservation.objects.count(), 1
        )

    def test_receipt_commit_failure(self):
        self.setup_checkout()
        form = self.form()
        self.assertTrue(form.is_valid())
        form.create_payment(self.user)
        Payment.objects.update(state=Payment.ACCEPTED)
        with (
            patch.object(Payment, "save", side_effect=RuntimeError("lost commit")),
            self.assertRaisesMessage(RuntimeError, "lost commit"),
        ):
            pending_payments()
        self.assertEqual(Payment.objects.get().state, Payment.ACCEPTED)
        self.assertEqual(HostedSettlement.objects.get().pk, Payment.objects.get().pk)
        self.assertEqual(Invoice.objects.count(), 1)
        pending_payments()
        self.assertEqual(Payment.objects.get().state, Payment.PROCESSED)
        self.assertEqual(Invoice.objects.count(), 1)

    def test_queued_repeat_and_late_settlement(self):
        self.setup_checkout()
        from wlhosted.integrations.tasks import repeat_billing  # noqa: PLC0415

        project = Project.objects.create(name="Project", slug="project")
        self.bill.add_project(project)
        project.add_user(self.user)
        original = Payment.objects.create(
            customer=self.customer,
            state=Payment.PROCESSED,
            amount=20,
            extra={"billing": self.bill.pk, "period": "m"},
            recurring="m",
            backend="pay",
        )
        self.bill.state = Billing.STATE_ACTIVE
        self.bill.payment = {"all": [str(original.pk)], "recurring": str(original.pk)}
        self.bill.save()
        end = timezone.now().date()
        Invoice.objects.create(
            billing=self.bill,
            start=end - timedelta(days=30),
            end=end,
            amount=20,
            payment={"pk": str(original.pk)},
        )
        self.run_action("register")
        queued = Event()

        def worker():
            try:
                queued.set()
                repeat_billing(self.bill.pk)
                pending_payments()
            finally:
                connections.close_all()

        with (
            patch("wlhosted.payments.models.fetch_url") as trigger,
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            with transaction.atomic():
                Billing.objects.select_for_update().get(pk=self.bill.pk)
                future = pool.submit(worker)
                self.assertTrue(queued.wait(timeout=10))
                self.run_action()
                late = Payment.objects.create(
                    customer=self.customer,
                    state=Payment.ACCEPTED,
                    amount=20,
                    extra={"billing": self.bill.pk, "period": "m"},
                    repeat=original,
                )
            future.result(timeout=30)
            trigger.assert_not_called()
        late.refresh_from_db()
        self.assertTrue(late.extra["hosted_reconciliation_required"])
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(Invoice.objects.count(), 1)
        self.bill.refresh_from_db()
        self.assertEqual(self.bill.payment["recurring"], str(original.pk))
