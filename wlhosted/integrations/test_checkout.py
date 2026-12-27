# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from threading import Barrier, Event
from unittest.mock import patch
from uuid import UUID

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
from weblate.billing.models import Billing, BillingEvent, Invoice, Plan
from weblate.billing.views import merge_billings
from weblate.trans.models import Project
from weblate.workspaces.models import Workspace

from wlhosted.integrations.authority import Authority, authority, checkout_url
from wlhosted.integrations.checkout import (
    Blocked,
    ReleaseCandidate,
    candidate_sources,
    obligation_payments,
    operate,
    verify_release,
)
from wlhosted.integrations.cutover import inventory, recover
from wlhosted.integrations.entitlements import EntitlementError, apply_entitlement
from wlhosted.integrations.forms import BillingForm
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    CheckoutAudit,
    CheckoutReservation,
    HostedSettlement,
    add_billing_owner,
    handle_received_payment,
)
from wlhosted.integrations.ownership import (
    Owner,
    billing_aliases,
    ownership,
    payment_billing_id,
)
from wlhosted.integrations.releases import send_release
from wlhosted.integrations.snapshots import (
    RetrySnapshot,
    SnapshotError,
    capture,
    deliver,
    post_snapshot,
)
from wlhosted.integrations.subscriptions import subscription_export
from wlhosted.integrations.tasks import (
    pending_payments,
    recurring_payments,
    refresh_recurring_activity,
)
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
PREFLIGHT = {"can_release": True, "release_recovery": 1}
REASON = "Step 06 sandbox"


def acknowledge(payload: dict) -> tuple[int, dict]:
    return 200, {
        "service_id": 123,
        "customer_id": 5678,
        "snapshot_at": payload["snapshot_at"],
    }


class CheckoutFixture(unittest.TestCase):
    def setup_checkout(self, *, billing_id=None):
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
            pk=billing_id,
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

    def test_changed_release_generation(self):
        self.run_action()
        self.sync()

        def newer(payload):
            self.assertIn("check_checkout_release", payload)
            state = capture_existing(self.bill.pk)
            BillingSyncState.objects.filter(pk=self.bill.pk).update(
                acknowledged_at=state.snapshot_at
            )
            return 200, PREFLIGHT

        def replacement(payload):
            self.assertIn("check_checkout_release", payload)
            CheckoutReservation.objects.update(
                created=timezone.now() + timedelta(seconds=1)
            )
            return 200, PREFLIGHT

        for change in (newer, replacement):
            self.post.side_effect = change
            with self.assertRaisesMessage(Blocked, "release_state_changed"):
                self.run_action("release")
            self.assertIsNone(CheckoutReservation.objects.get().release_id)

        def changed_customer(payload):
            self.assertIn("check_checkout_release", payload)
            other = Customer.objects.create(origin=get_origin(), user_id=-1)
            BillingSyncState.objects.update(customer_id=other.pk)
            return 200, PREFLIGHT

        self.post.side_effect = changed_customer
        with self.assertRaisesMessage(Blocked, "payer_conflict"):
            self.run_action("release")
        self.assertIsNone(CheckoutReservation.objects.get().release_id)

    def test_activation_during_preflight(self):
        self.run_action()
        self.sync()

        def activate(payload):
            self.assertIn("check_checkout_release", payload)
            apply_entitlement(snapshot(self.bill))
            return 200, PREFLIGHT

        self.post.side_effect = activate
        with self.assertRaisesMessage(Blocked, "external_billing"):
            self.run_action("release")
        self.assertIsNone(CheckoutReservation.objects.get().release_id)
        self.bill.refresh_from_db()
        self.assertEqual(authority(self.bill), Authority.EXTERNAL)

    def test_release(self):
        self.run_action()
        self.sync()
        self.assertEqual(self.run_action("release", apply=False), "would_release")
        self.post.side_effect = lambda _payload: (
            (200, PREFLIGHT)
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
                "billing": self.bill.pk,
                "customer_id": self.customer.pk,
                "service_id": 123,
                "release_id": str(lock.release_id),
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

    @override_settings(PAYMENT_RECURRING_ACTIVITY_ENABLED=True)
    def test_activity_conflict(self):
        self.run_action()
        self.sync()
        apply_entitlement(snapshot(self.bill))
        state = capture_existing(self.bill.pk)
        self.assertIn("recurring_activity", state.payload)
        self.post.side_effect = [
            (
                409,
                {
                    "error": "payment_customer_conflict",
                    "billing": self.bill.pk,
                    "customer_id": 5678,
                },
            ),
            acknowledge(state.payload),
        ]
        deliver(state)
        fallback = self.post.call_args.args[0]
        self.assertNotIn("recurring_activity", fallback)
        self.assertEqual(fallback["administrators"], state.payload["administrators"])
        self.assertEqual(fallback["payment_ids"], [])
        state.refresh_from_db()
        self.assertTrue(state.association_conflict)
        self.post.side_effect = acknowledge
        deliver(state)
        self.assertNotIn("recurring_activity", self.post.call_args.args[0])
        state.refresh_from_db()
        self.assertTrue(state.association_conflict)
        state = capture_existing(self.bill.pk)
        self.assertNotIn("recurring_activity", state.payload)
        deliver(state)
        self.assertIn("recurring_activity", capture_existing(self.bill.pk).payload)

    @override_settings(PAYMENT_RECURRING_ACTIVITY_ENABLED=True)
    def test_activity_after_removal(self):
        self.run_action()
        self.sync()
        apply_entitlement(snapshot(self.bill))
        data = snapshot(self.bill)
        data.update(
            revision=18,
            state="expired",
            paid_until=(timezone.now() - timedelta(days=30)).isoformat(),
        )
        apply_entitlement(data)
        Billing.objects.filter(pk=self.bill.pk).update(state=Billing.STATE_TERMINATED)
        self.assertNotIn("recurring_activity", capture_existing(self.bill.pk).payload)
        self.bill.billinglog_set.create(event=BillingEvent.REMOVED)
        state = capture_existing(self.bill.pk)
        self.assertIn("recurring_activity", state.payload)
        self.assertEqual(state.payload["state"], "terminated")

    @override_settings(PAYMENT_RECURRING_ACTIVITY_ENABLED=True)
    def test_activity_drift(self):
        self.run_action()
        self.sync()
        apply_entitlement(snapshot(self.bill))
        self.bill.refresh_from_db()
        for model, changes in (
            (Billing, {"external_paid_until": timezone.now()}),
            (
                Billing,
                {
                    "plan": Plan.objects.create(
                        name="Other", slug="other", price=1, yearly_price=10
                    )
                },
            ),
            (BillingSyncState, {"service_id": 987}),
            (BillingSyncState, {"customer_id": 987}),
            (BillingEntitlementState, {"subscription_id": 987}),
            (BillingEntitlementState, {"revision": 987}),
        ):
            with self.subTest(changes=changes):
                query = model.objects.filter(pk=self.bill.pk)
                original = query.values(*changes).get()
                query.update(**changes)
                self.assertNotIn(
                    "recurring_activity", capture_existing(self.bill.pk).payload
                )
                query.update(**original)
        BillingEntitlementState.objects.filter(pk=self.bill.pk).delete()
        self.assertNotIn("recurring_activity", capture_existing(self.bill.pk).payload)

    @patch("wlhosted.integrations.tasks.capture_hosted_snapshot.delay")
    def test_activity_refresh(self, enqueue):
        self.run_action()
        self.sync()
        apply_entitlement(snapshot(self.bill))
        Billing.objects.create(
            plan=self.plan, payment_mode=Billing.PaymentMode.EXTERNAL
        )
        enqueue.reset_mock()
        refresh_recurring_activity()
        enqueue.assert_not_called()
        with self.settings(PAYMENT_RECURRING_ACTIVITY_ENABLED=True):
            refresh_recurring_activity()
            enqueue.assert_called_once_with(self.bill.pk)
            enqueue.reset_mock()
            BillingEntitlementState.objects.all().delete()
            refresh_recurring_activity()
            enqueue.assert_not_called()

    @override_settings(PAYMENT_RECURRING_ACTIVITY_ENABLED=True)
    def test_external_activity_and_website_children(self):
        self.run_action()
        self.sync()
        apply_entitlement(snapshot(self.bill))
        state = capture_existing(self.bill.pk)
        evidence = state.payload["recurring_activity"]
        self.assertEqual(evidence["service"], 123)
        self.assertFalse(evidence["has_project_admin"])
        parent = Payment.objects.create(
            customer=self.customer,
            amount=20,
            state=Payment.PROCESSED,
            extra={"billing": self.bill.pk},
            recurring="m",
            backend="thepay2-card",
        )
        child = Payment.objects.create(
            customer=self.customer,
            amount=30,
            state=Payment.ACCEPTED,
            repeat=parent,
            backend=parent.backend,
            extra={
                "hosted_checkout": True,
                "service": 123,
                "hosted_billing": self.bill.pk,
                "subscription": 456,
                "hosted_automatic": True,
                "hosted_generation": 1,
            },
        )
        self.assertEqual(ownership(child), Owner.WEBSITE)
        pending_payments()
        child.refresh_from_db()
        self.assertEqual(child.state, Payment.ACCEPTED)
        Billing.objects.filter(pk=self.bill.pk).update(
            payment={"all": [str(parent.pk), str(child.pk)]}
        )
        self.assertEqual(
            capture_existing(self.bill.pk).payload["payment_ids"], [str(parent.pk)]
        )
        with self.settings(PAYMENT_WEBSITE_CHECKOUT_ENABLED=False):
            self.sync()
            self.bill.refresh_from_db()
            self.assertIsNotNone(checkout_url(self.bill, self.user))
            with self.settings(PAYMENT_SNAPSHOT_ENABLED=False):
                self.assertIsNone(checkout_url(self.bill, self.user))
        child.extra["billing"] = self.bill.pk
        self.assertEqual(ownership(child), Owner.CONFLICT)

    @override_settings(
        PAYMENT_RECURRING_ACTIVITY_ENABLED=True, BILLING_INACTIVE_RECURRING_DAYS=180
    )
    def test_inactive_external_workspace(self):
        self.run_action()
        self.sync()
        apply_entitlement(snapshot(self.bill))
        project = Project.objects.create(name="Project", slug="inactive-project")
        self.bill.add_project(project)
        stamp = timezone.now() - timedelta(days=181)
        with patch.object(Billing, "get_latest_upstream_commit", return_value=stamp):
            data = capture_existing(self.bill.pk).payload["recurring_activity"]
        self.assertTrue(data["has_projects"])
        self.assertEqual(data["findings"]["latest_commit"], stamp.isoformat())
        with self.settings(PAYMENT_RECURRING_ACTIVITY_ENABLED=False):
            self.assertNotIn(
                "recurring_activity", capture_existing(self.bill.pk).payload
            )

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

    def test_confirmed_customer_mismatch(self):
        form = self.form()
        self.assertTrue(form.is_valid())
        payment = form.create_payment(self.user)
        Payment.objects.filter(pk=payment.pk).update(state=Payment.ACCEPTED)
        other = Customer.objects.create(origin=get_origin(), user_id=-1)
        BillingSyncState.objects.filter(pk=self.bill.pk).update(customer_id=other.pk)
        with self.assertLogs("wlhosted.integrations.models", level="WARNING") as logs:
            pending_payments()
        self.assertEqual(len(logs.records), 1)
        self.assertIn("billing customer mismatch", logs.output[0])
        self.assertNotIn(str(payment.pk), logs.output[0])
        held = Payment.objects.get(pk=payment.pk)
        self.assertEqual(held.state, Payment.ACCEPTED)
        self.assertEqual(
            held.extra, {**payment.extra, "hosted_reconciliation_required": True}
        )
        self.assertTrue(inventory()["outstanding"][0]["reconciliation_required"])
        with (
            self.assertNoLogs("wlhosted.integrations.models"),
            patch("wlhosted.integrations.tasks.handle_received_payment") as settle,
        ):
            pending_payments()
            BillingSyncState.objects.filter(pk=self.bill.pk).update(
                customer_id=payment.customer_id
            )
            pending_payments()
            settle.assert_not_called()
            self.assertIsNone(handle_received_payment(held))
        self.bill.refresh_from_db()
        self.assertTrue(self.bill.is_trial)
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(HostedSettlement.objects.exists())

    def test_unavailable_customer_retries(self):
        form = self.form()
        self.assertTrue(form.is_valid())
        payment = form.create_payment(self.user)
        Payment.objects.filter(pk=payment.pk).update(state=Payment.ACCEPTED)
        states = BillingSyncState.objects.filter(pk=self.bill.pk)
        other = Customer.objects.create(origin=get_origin(), user_id=-1)
        foreign = Customer.objects.create(origin="https://example.net", user_id=-1)
        for changes in (
            {"customer_id": None},
            {"customer_id": foreign.pk + 1},
            {"customer_id": foreign.pk},
            {"customer_id": other.pk, "association_conflict": True},
            {"customer_id": other.pk, "association_conflict": False, "deleted": True},
            None,
        ):
            with self.subTest(changes=changes):
                if changes is None:
                    states.delete()
                else:
                    states.update(**changes)
                with self.assertNoLogs("wlhosted.integrations.models"):
                    pending_payments()
                fresh = Payment.objects.get(pk=payment.pk)
                self.assertEqual(fresh.state, Payment.ACCEPTED)
                self.assertEqual(fresh.extra, payment.extra)
                self.assertFalse(Invoice.objects.exists())
                self.assertFalse(HostedSettlement.objects.exists())
        BillingSyncState.objects.create(
            pk=self.bill.pk, customer_id=payment.customer_id
        )
        pending_payments()
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.PROCESSED)
        self.assertEqual(Invoice.objects.count(), 1)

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


def resolution(payload, outcome):
    data = payload["resolve_checkout_release"]
    snapshot_data = data["snapshot"]
    return 200, {
        **{key: value for key, value in data.items() if key != "snapshot"},
        "outcome": outcome,
        "invalidated": outcome != "released",
        "snapshot_at": snapshot_data["snapshot_at"],
    }


@override_settings(**CONFIG)
class ReleaseRecoveryTest(CheckoutFixture, TestCase):
    databases = "__all__"

    def setUp(self):
        self.setup_checkout()
        self.run_action()
        self.sync()
        self.post.reset_mock()

    def pending(self):
        self.post.side_effect = [
            (200, PREFLIGHT),
            RetrySnapshot("lost acknowledgement"),
        ]
        with self.assertRaises(RetrySnapshot):
            self.run_action("release")
        lock = CheckoutReservation.objects.get()
        self.assertIsNotNone(lock.release_id)
        self.assertFalse(self.form().is_valid())
        self.post.reset_mock()
        return lock

    def revoke(self):
        self.user.team_memberships.filter(
            group__defining_workspace=self.bill.workspace
        ).delete()
        return capture_existing(self.bill.pk)

    def test_require_capability(self):
        for body in (
            {"can_release": True},
            {"can_release": True, "release_recovery": True},
        ):
            self.post.side_effect = None
            self.post.return_value = (200, body)
            with self.assertRaisesMessage(Blocked, "website_release_unavailable"):
                self.run_action("release")
        self.assertIsNone(CheckoutReservation.objects.get().release_id)

    def test_persistent_conflict(self):
        self.post.side_effect = [
            (200, PREFLIGHT),
            (409, {"error": "outstanding_payment"}),
            (409, {"error": "checkout_release_conflict"}),
        ]
        with self.assertRaises(RetrySnapshot):
            self.run_action("release")
        lock = CheckoutReservation.objects.get()
        self.assertIsNotNone(lock.release_id)
        self.assertFalse(self.form().is_valid())
        self.revoke()
        self.post.side_effect = lambda payload: resolution(payload, "rejected")
        self.sync()
        self.assertEqual(
            self.post.call_args.args[0]["resolve_checkout_release"]["snapshot"][
                "administrators"
            ],
            [],
        )
        self.assertEqual(authority(self.bill), Authority.RESERVED)

    def test_activation(self):
        def activate(payload):
            if "check_checkout_release" in payload:
                return 200, PREFLIGHT
            if "release_checkout" in payload:
                with self.assertRaises(EntitlementError):
                    apply_entitlement(snapshot(self.bill))
                return 409, {"error": "checkout_authority_conflict"}
            return resolution(payload, "activated")

        self.post.side_effect = activate
        self.assertEqual(self.run_action("release"), "release_activated")
        self.assertEqual(authority(self.bill), Authority.RESERVED)
        self.assertFalse(self.form().is_valid())
        self.assertEqual(apply_entitlement(snapshot(self.bill)), "applied")
        self.bill.refresh_from_db()
        self.assertEqual(authority(self.bill), Authority.EXTERNAL)

    def test_recover_command(self):
        lock = self.pending()
        self.assertEqual(self.run_action("recover", apply=False), "would_recover")
        self.post.assert_not_called()
        self.post.side_effect = lambda payload: resolution(payload, "published")
        out = StringIO()
        with self.settings(PAYMENT_WEBSITE_CHECKOUT_ENABLED=False):
            call_command(
                "hosted_checkout",
                "recover",
                "--billing",
                str(self.bill.pk),
                "--service",
                "123",
                "--reason",
                REASON,
                "--apply",
                "--format",
                "json",
                stdout=out,
            )
        data = json.loads(out.getvalue())
        self.assertEqual(data["release_outcome"], "published")
        self.assertFalse(data["release_pending"])
        self.assertEqual(CheckoutReservation.objects.get().created, lock.created)
        self.assertEqual(apply_entitlement(snapshot(self.bill)), "applied")

    def test_rejection_revokes_and_restores_reservation(self):
        lock = self.pending()
        state = self.revoke()
        self.post.side_effect = lambda payload: resolution(payload, "rejected")
        self.sync()
        data = self.post.call_args.args[0]["resolve_checkout_release"]
        self.assertEqual(data["release_id"], str(lock.release_id))
        self.assertEqual(data["reserved_at"], lock.release_snapshot_at.isoformat())
        self.assertEqual(data["snapshot"]["administrators"], [])
        self.assertEqual(data["snapshot"]["website_checkout_service"], 123)
        state.refresh_from_db()
        self.assertEqual(state.acknowledged_at, state.snapshot_at)
        self.assertEqual(authority(self.bill), Authority.RESERVED)
        self.assertEqual(CheckoutReservation.objects.get().created, lock.created)
        self.assertIsNone(CheckoutReservation.objects.get().release_id)
        self.assertTrue(
            CheckoutAudit.objects.filter(
                action="release_rejected", reason=str(lock.release_id)
            ).exists()
        )
        self.assertTrue(CheckoutAudit.objects.filter(action="reserved").exists())
        self.post.side_effect = acknowledge
        self.sync()
        self.assertEqual(self.post.call_args.args[0]["website_checkout_service"], 123)
        self.assertNotEqual(self.pending().release_id, lock.release_id)

    def test_lost_ack_and_newer_snapshot(self):
        self.pending()
        state = self.revoke()
        self.post.side_effect = lambda payload: resolution(payload, "released")
        self.sync()
        data = self.post.call_args.args[0]["resolve_checkout_release"]
        self.assertEqual(data["snapshot"]["administrators"], [])
        self.assertEqual(data["snapshot"]["website_checkout_service"], 123)
        state.refresh_from_db()
        self.assertNotIn("website_checkout_service", state.payload)
        self.assertEqual(state.snapshot_at, state.acknowledged_at)
        self.assertEqual(authority(self.bill), Authority.LOCAL)
        self.assertEqual(CheckoutAudit.objects.filter(action="released").count(), 1)

    def test_deleted_snapshot_during_recovery(self):
        lock = self.pending()
        self.post.side_effect = lambda payload: resolution(payload, "released")
        capture(self.bill.pk, deleted=True)
        self.sync()
        data = self.post.call_args.args[0]["resolve_checkout_release"]
        self.assertTrue(data["snapshot"]["deleted"])
        self.assertEqual(data["snapshot"]["administrators"], [])
        state = BillingSyncState.objects.get(pk=self.bill.pk)
        self.assertEqual(state.snapshot_at, state.acknowledged_at)
        self.assertEqual(CheckoutReservation.objects.get().release_id, lock.release_id)
        self.assertEqual(authority(self.bill), Authority.INCONSISTENT)

    def test_recover_deleted_billing(self):
        lock = self.pending()
        pk = self.bill.pk
        self.bill.delete()
        self.assertFalse(Billing.objects.filter(pk=pk).exists())
        self.assertEqual(
            operate("status", pk, 123, "", apply=False)["status"], "deleted"
        )
        self.assertEqual(
            operate("recover", pk, 123, REASON, apply=False)["status"], "would_recover"
        )
        self.post.assert_not_called()
        self.post.side_effect = lambda payload: resolution(payload, "released")
        for _ in range(2):
            out = StringIO()
            call_command(
                "hosted_checkout",
                "recover",
                "--billing",
                str(pk),
                "--service",
                "123",
                "--reason",
                REASON,
                "--format=json",
                "--apply",
                stdout=out,
            )
            result = json.loads(out.getvalue())
            self.assertEqual(result["status"], "release_pending")
            self.assertEqual(result["release_id"], str(lock.release_id))
        data = self.post.call_args.args[0]["resolve_checkout_release"]
        self.assertTrue(data["snapshot"]["deleted"])
        self.assertEqual(data["snapshot"]["administrators"], [])
        self.assertEqual(data["snapshot"]["website_checkout_service"], 123)
        self.assertEqual(
            CheckoutAudit.objects.filter(action="release_deleted").count(), 1
        )
        self.post.reset_mock()
        BillingSyncState.objects.filter(pk=pk).delete()
        with self.assertRaisesMessage(Blocked, "missing_release_snapshot"):
            operate("recover", pk, 123, REASON, apply=True)
        self.post.assert_not_called()

    def test_failed_recovery_command(self):
        lock = self.pending()
        self.post.side_effect = RetrySnapshot("timeout")
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command(
                "hosted_checkout",
                "recover",
                "--billing",
                str(self.bill.pk),
                "--service",
                "123",
                "--reason",
                REASON,
                "--apply",
                "--format",
                "json",
                stdout=out,
            )
        data = json.loads(out.getvalue())
        self.assertEqual(data["status"], "blocked")
        self.assertTrue(data["release_pending"])
        self.assertEqual(data["release_id"], str(lock.release_id))
        self.assertEqual(data["release_outcome"], "unknown")

    def test_unknown_outcome(self):
        lock = self.pending()
        self.post.side_effect = None
        for result in (
            (409, {"error": "checkout_authority_conflict"}),
            (400, {}),
            (200, {}),
        ):
            self.post.return_value = result
            with self.assertRaises(SnapshotError):
                self.run_action("recover")
        for update in (
            {"release_id": "invalid"},
            {"workspace_id": "stale"},
            {"reserved_at": "stale"},
            {"invalidated": False},
            {"outcome": "unknown"},
            {"service_id": True},
        ):

            def wrong(payload, update=update):
                status, body = resolution(payload, "rejected")
                return status, {**body, **update}

            self.post.side_effect = wrong
            with self.assertRaises(SnapshotError):
                self.run_action("recover")
        self.assertEqual(CheckoutReservation.objects.get().release_id, lock.release_id)
        self.assertEqual(
            operate("status", self.bill.pk, 123, "", apply=False)["release_outcome"],
            "unknown",
        )
        self.assertFalse(self.form().is_valid())

    def test_stale_recovery(self):
        lock = self.pending()

        def supersede(payload):
            self.revoke()
            return resolution(payload, "released")

        self.post.side_effect = supersede
        with self.assertRaises(SnapshotError):
            self.run_action("recover")
        self.assertEqual(CheckoutReservation.objects.get().release_id, lock.release_id)

    def test_confirmation_with_noncanonical_obligation(self):
        lock = self.pending()
        Payment.objects.create(
            customer=self.customer,
            state=Payment.PENDING,
            amount=10,
            extra={"billing": f"0{self.bill.pk}"},
        )
        self.post.side_effect = lambda payload: resolution(payload, "released")
        self.assertEqual(self.run_action("recover"), "release_confirmed")
        self.assertEqual(CheckoutReservation.objects.get().release_id, lock.release_id)
        self.assertFalse(self.form().is_valid())

    def test_confirmed_but_blocked(self):
        lock = self.pending()
        payment = Payment.objects.create(
            customer=self.customer,
            state=Payment.PENDING,
            amount=10,
            extra={"billing": self.bill.pk},
        )
        self.post.side_effect = lambda payload: resolution(payload, "released")
        self.assertEqual(self.run_action("recover"), "release_confirmed")
        self.assertFalse(self.form().is_valid())
        state = self.revoke()
        self.sync()
        state.refresh_from_db()
        self.assertEqual(state.acknowledged_at, state.snapshot_at)
        self.assertEqual(CheckoutReservation.objects.get().release_id, lock.release_id)
        self.assertEqual(
            CheckoutAudit.objects.filter(action="release_confirmed").count(), 1
        )
        self.post.side_effect = lambda payload: resolution(payload, "rejected")
        with self.assertRaisesMessage(SnapshotError, "Conflicting release decisions"):
            self.run_action("recover")
        Payment.objects.filter(pk=payment.pk).update(state=Payment.REJECTED)
        self.post.side_effect = lambda payload: resolution(payload, "released")
        self.assertEqual(self.run_action("recover"), "released")


@override_settings(**CONFIG)
class MergedCheckoutTest(CheckoutFixture, TestCase):
    databases = "__all__"

    def setUp(self):
        # Match the website reconstruction fixture 40 -> 41 -> 42.
        self.setup_checkout(billing_id=42)

    def merge(self, source, target, *, destination=None):
        return (destination or self.bill).billinglog_set.create(
            event=core.BillingEvent.MERGED,
            details={
                "source_billing": {"id": source},
                "target_billing": {"id": target},
            },
            user=self.user,
        )

    def purchase(self, tag):
        payment = Payment.objects.create(
            customer=self.customer,
            state=Payment.PROCESSED,
            amount=20,
            extra={"billing": tag, "period": "m"},
            recurring="m",
        )
        self.bill.state = Billing.STATE_ACTIVE
        self.bill.payment = {"all": [str(payment.pk)], "recurring": str(payment.pk)}
        self.bill.save()
        self.run_action("register")
        return payment

    def test_payment_billing_id(self):
        for tag in (42, "42", "042", "\uff14\uff12", "\u06604\u0662"):
            with self.subTest(tag=tag):
                self.assertEqual(payment_billing_id(tag), 42)
        invalid_tags: tuple[object, ...] = (
            None,
            True,
            False,
            [],
            {},
            42.0,
            "",
            " 42",
            "+42",
            "4.2",
            0,
            "00",
            -1,
            2**31,
            "00000000042",
        )
        for invalid in invalid_tags:
            with self.subTest(tag=invalid):
                self.assertIsNone(payment_billing_id(invalid))

    def test_batch_alias_lookup(self):
        other = Billing.objects.create(pk=43, plan=self.plan)
        pairs = []
        for bill in (self.bill, other):
            receipt = Payment.objects.create(
                customer=self.customer, state=Payment.PROCESSED, amount=10, extra={}
            )
            bill.billinglog_set.create(
                event=core.BillingEvent.PAYMENT,
                details={"payment_id": str(receipt.pk)},
                user=self.user,
            )
            pairs.append((bill.pk, receipt.pk, self.customer.pk))
        with patch(
            "wlhosted.integrations.cutover.billing_aliases", wraps=billing_aliases
        ) as lookup:
            self.assertEqual(len(recover(pairs, apply=False)), 2)
            lookup.assert_called_once_with({42, 43})
        Payment.objects.create(
            customer=self.customer,
            state=Payment.PROCESSED,
            amount=10,
            extra={"billing": "00000000043"},
        )
        with self.assertRaisesMessage(CommandError, "noncanonical_billing_tag"):
            recover(pairs, apply=True)
        self.bill.refresh_from_db()
        self.assertFalse(self.bill.payment.get("all"))
        self.assertEqual(self.run_action(apply=False), "would_reserve")
        Payment.objects.create(
            customer=self.customer,
            state=Payment.PENDING,
            amount=10,
            extra={"billing": "042"},
        )
        with self.assertRaisesMessage(Blocked, "noncanonical_billing_tag"):
            self.run_action()

    def test_malformed_acceptance(self):
        tags: tuple[object, ...] = (
            None,
            False,
            {},
            [],
            "bad",
            "00000000042",
            0,
            -1,
            2**31,
        )
        for tag in tags:
            with self.subTest(tag=tag):
                extra = {"billing": tag, "period": "m"}
                payment = Payment.objects.create(
                    customer=self.customer,
                    amount=10,
                    state=Payment.ACCEPTED,
                    extra=extra,
                )
                with self.assertLogs(
                    "wlhosted.integrations.models", level="WARNING"
                ) as logged:
                    pending_payments()
                self.assertIn("invalid billing tag", logged.output[0])
                self.assertNotIn(str(payment.pk), logged.output[0])
                payment.refresh_from_db()
                self.assertEqual(payment.state, Payment.ACCEPTED)
                self.assertEqual(
                    payment.extra, {**extra, "hosted_reconciliation_required": True}
                )
        with patch("wlhosted.integrations.tasks.handle_received_payment") as settle:
            pending_payments()
            settle.assert_not_called()
        self.assertTrue(
            all(item["reconciliation_required"] for item in inventory()["outstanding"])
        )
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(HostedSettlement.objects.exists())
        self.bill.refresh_from_db()
        self.assertTrue(self.bill.is_trial)

    def test_stale_malformed_acceptance(self):
        payment = Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.ACCEPTED,
            extra={"billing": True},
        )
        for changes in (
            {"state": Payment.REJECTED},
            {"extra": {"billing": 1}},
            {"extra": {"hosted_checkout": True, "hosted_billing": 42, "service": 123}},
        ):
            with self.subTest(changes=changes):
                Payment.objects.filter(pk=payment.pk).update(
                    **{"state": Payment.ACCEPTED, "extra": payment.extra, **changes}
                )
                self.assertIsNone(handle_received_payment(payment))
                self.assertNotIn(
                    "hosted_reconciliation_required",
                    Payment.objects.get(pk=payment.pk).extra,
                )
        self.assertFalse(HostedSettlement.objects.exists())

    def test_malformed_rejection(self):
        tags: tuple[object, ...] = (None, True, [], "bad", "00000000042")
        for tag in tags:
            with self.subTest(tag=tag):
                payment = Payment.objects.create(
                    customer=self.customer,
                    amount=10,
                    state=Payment.REJECTED,
                    extra={"billing": tag},
                )
                with self.assertLogs(
                    "wlhosted.integrations.models", level="ERROR"
                ) as logged:
                    pending_payments()
                    pending_payments()
                self.assertEqual(len(logged.output), 1)
                self.assertIn("invalid billing tag", logged.output[0])
                self.assertNotIn(str(payment.pk), logged.output[0])
                payment.refresh_from_db()
                self.assertTrue(payment.extra["billing_rejection_logged"])
                self.assertEqual(payment.extra["billing"], tag)
        self.assertFalse(
            self.bill.billinglog_set.filter(
                event=core.BillingEvent.PAYMENT_REJECTED
            ).exists()
        )

    def test_noncanonical_obligations(self):
        other = Customer.objects.create(origin=get_origin(), user_id=-1)
        payment = Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.PENDING,
            extra={"billing": "043"},
        )
        self.assertEqual(self.run_action(apply=False), "would_reserve")
        for tag, state, payer, held in (
            ("042", Payment.NEW, self.customer, False),
            ("0000000042", Payment.PENDING, self.customer, False),
            ("00000000042", Payment.PENDING, self.customer, False),
            ("\u0660" * 5000 + "42", Payment.PROCESSED, self.customer, False),
            ("\uff14\uff12", Payment.ACCEPTED, other, False),
            ("\u06604\u0662", Payment.PROCESSED, self.customer, False),
            ("042", Payment.ACCEPTED, self.customer, True),
        ):
            with self.subTest(tag=tag, state=state):
                Payment.objects.filter(pk=payment.pk).update(
                    customer=payer,
                    state=state,
                    extra={"billing": tag, "hosted_reconciliation_required": held},
                )
                with self.assertRaisesMessage(Blocked, "noncanonical_billing_tag"):
                    self.run_action()
                payment.refresh_from_db()
                self.assertEqual(payment.extra["billing"], tag)
        self.assertEqual(inventory()["outstanding"][0]["billing"], "042")
        self.assertFalse(CheckoutReservation.objects.exists())

    def test_noncanonical_merge_family(self):
        self.merge(40, 41)
        self.merge(41, 42)
        self.purchase(40)
        self.run_action()
        self.sync()
        parent = Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.PROCESSED,
            extra={"billing": "\uff1041"},
        )
        child = Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.PENDING,
            repeat=parent,
            extra={"billing": 43},
        )
        grandchild = Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.PENDING,
            repeat=child,
            extra={"billing": 44},
        )
        family = obligation_payments({40, 41, 42}, set(), self.customer.pk, 123)
        self.assertIn(grandchild, family)
        grandchild.delete()
        self.assertIn(child, family)
        self.assertIn(parent, family)
        child.delete()
        with self.assertRaises(EntitlementError):
            apply_entitlement(snapshot(self.bill))
        with self.assertRaisesMessage(Blocked, "noncanonical_billing_tag"):
            self.run_action("release")
        self.assertEqual(authority(self.bill), Authority.RESERVED)

    def test_alias_cannot_prove_merge(self):
        self.merge(40, 42)
        self.purchase("00000000040")
        with self.assertRaisesMessage(Blocked, "noncanonical_billing_tag"):
            self.run_action()

    def test_noncanonical_cutover(self):
        receipt = Payment.objects.create(
            customer=self.customer, state=Payment.PROCESSED, amount=10, extra={}
        )
        self.bill.billinglog_set.create(
            event=core.BillingEvent.PAYMENT,
            details={"payment_id": str(receipt.pk)},
            user=self.user,
        )
        Payment.objects.create(
            customer=self.customer,
            state=Payment.PROCESSED,
            amount=10,
            extra={"billing": "00000000042"},
        )
        for apply in (False, True):
            with (
                self.subTest(apply=apply),
                self.assertRaisesMessage(CommandError, "noncanonical_billing_tag"),
            ):
                recover([(42, receipt.pk, self.customer.pk)], apply=apply)
        self.bill.refresh_from_db()
        self.assertFalse(self.bill.payment.get("all"))

    def test_legacy_tag_routing(self):
        form = self.form()
        self.assertTrue(form.is_valid())
        payment = form.create_payment(self.user)
        payment.extra["billing"] = "042"
        payment.state = Payment.ACCEPTED
        with patch("wlhosted.integrations.signals.queue_snapshot") as queue:
            payment.save()
            queue.assert_called_once_with(42, "payments_db")
        for _ in range(2):
            Payment.objects.filter(pk=payment.pk).update(state=Payment.ACCEPTED)
            pending_payments()
            payment.refresh_from_db()
            self.assertEqual(payment.state, Payment.PROCESSED)
            self.assertEqual(payment.extra["billing"], "042")
        self.assertEqual(Invoice.objects.count(), 1)
        rejected = Payment.objects.create(
            customer=self.customer,
            state=Payment.REJECTED,
            amount=10,
            extra={"billing": "\uff14\uff12"},
        )
        pending_payments()
        rejected.refresh_from_db()
        self.assertTrue(rejected.extra["billing_rejection_logged"])
        self.assertEqual(rejected.extra["billing"], "\uff14\uff12")
        self.assertEqual(
            self.bill.billinglog_set.filter(
                event=core.BillingEvent.PAYMENT_REJECTED
            ).count(),
            1,
        )

    def test_missing_source_requires_independent_evidence(self):
        self.merge(40, 42)
        with self.assertRaisesMessage(Blocked, "unverified_merge_source"):
            self.run_action()
        Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.PROCESSED,
            extra={"billing": 40},
        )
        with self.assertRaisesMessage(Blocked, "unverified_merge_source"):
            self.run_action()
        self.assertFalse(CheckoutReservation.objects.exists())

    def test_missing_source_on_unrelated_branch(self):
        self.merge(40, 42)
        self.merge(41, 42)
        self.purchase(40)
        with self.assertRaisesMessage(Blocked, "unverified_merge_source"):
            self.run_action()

    def test_deleted_source(self):
        source = Billing.objects.create(pk=40, plan=self.plan)
        self.merge(source.pk, 42)
        BillingSyncState.objects.create(
            pk=40, customer_id=self.customer.pk, service_id=111
        )
        source.delete()
        state = BillingSyncState.objects.get(pk=40)
        self.assertTrue(state.deleted)
        self.assertEqual(self.run_action(apply=False), "would_reserve")
        for updates in (
            {"customer_id": None},
            {"customer_id": self.customer.pk + 1},
            {"payload": {**state.payload, "billing": 41}},
            {"payload": {**state.payload, "deleted": False}},
        ):
            with self.subTest(updates=updates):
                BillingSyncState.objects.filter(pk=40).update(**updates)
                with self.assertRaises(Blocked):
                    self.run_action()
                state.save()
        self.run_action()
        self.sync()
        BillingSyncState.objects.filter(pk=40).delete()
        with self.assertRaises(EntitlementError):
            apply_entitlement(snapshot(self.bill))
        with self.assertRaisesMessage(Blocked, "unverified_merge_source"):
            self.run_action("release", apply=False)
        self.assertEqual(authority(self.bill), Authority.RESERVED)

    def test_transferred_receipt_proves_deleted_source(self):
        self.merge(40, 41)
        self.merge(41, 42)
        payment = Payment.objects.create(
            customer=self.customer,
            state=Payment.PROCESSED,
            amount=10,
            extra={"billing": "40"},
        )
        self.bill.billinglog_set.create(
            event=core.BillingEvent.PAYMENT,
            details={"payment_id": str(payment.pk)},
            user=self.user,
        )
        self.run_action("register")
        self.assertEqual(self.run_action(), "reserved")
        self.assertFalse(CheckoutReservation.objects.get().first_purchase)

    def test_single_merge(self):
        source = Billing.objects.create(pk=40, plan=self.plan)
        self.merge(source.pk, self.bill.pk)
        payment = self.purchase(str(source.pk))
        self.assertEqual(self.run_action(), "reserved")
        self.sync()
        self.assertEqual(apply_entitlement(snapshot(self.bill)), "applied")
        payment.refresh_from_db()
        self.assertEqual(payment.extra["billing"], str(source.pk))

    def test_chained_merge(self):
        self.merge(40, 41)
        self.merge(41, self.bill.pk)
        self.merge(41, self.bill.pk)
        payment = self.purchase(40)
        before = self.bill.payment.copy()
        self.run_action()
        self.sync()
        self.assertFalse(CheckoutReservation.objects.get().first_purchase)
        self.assertEqual(apply_entitlement(snapshot(self.bill)), "applied")
        self.bill.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(self.bill.payment, before)
        self.assertEqual(payment.extra, {"billing": 40, "period": "m"})

    def test_merged_release_contract(self):
        # Match website MergedReleaseTest and exercise the signed wire format.
        Workspace.objects.filter(pk=self.bill.workspace_id).update(name="Sandbox")
        self.merge(40, 41)
        self.merge(41, 42)
        payment = self.purchase(40)
        self.run_action()
        self.sync()
        state = BillingSyncState.objects.get(pk=42)
        identity = {
            "billing": 42,
            "customer_id": 5678,
            "service_id": 123,
            "workspace_id": str(self.bill.workspace_id),
            "reserved_at": state.payload["snapshot_at"],
        }

        def website(method, url, *, data, **kwargs):
            self.assertEqual(
                (method, url), ("POST", "https://sandbox.example/api/hosted/")
            )
            payload = loads(
                data["payload"],
                key=TEST_PAYMENT_SECRET,
                salt="weblate.hosted",
                max_age=300,
            )
            if "check_checkout_release" in payload:
                self.assertEqual(payload, {"check_checkout_release": identity})
                return httpx2.Response(200, json=PREFLIGHT)
            request = payload["release_checkout"]
            snapshot_data = request.pop("snapshot")
            release_id = request.pop("release_id")
            self.assertEqual(request, identity)
            self.assertEqual(snapshot_data["workspace_name"], "Sandbox")
            self.assertEqual(snapshot_data["payment_ids"], [str(payment.pk)])
            self.assertNotIn("website_checkout_service", snapshot_data)
            return httpx2.Response(
                200,
                json={
                    "released": True,
                    "release_id": release_id,
                    "billing": 42,
                    "customer_id": 5678,
                    "service_id": 123,
                    "snapshot_at": snapshot_data["snapshot_at"],
                },
            )

        self.post.side_effect = post_snapshot
        with patch("wlhosted.integrations.snapshots.fetch_url", side_effect=website):
            self.assertEqual(self.run_action("release"), "released")
        self.assertEqual(authority(self.bill), Authority.LOCAL)
        payment.refresh_from_db()
        self.assertEqual(payment.extra["billing"], 40)

    def test_invalid_merge(self):
        dest = self.bill.pk
        for edges in (
            [(40, 41)],
            [(dest, dest)],
            [(40, 41), (41, 40), (40, dest)],
            [(40, dest), (40, 41), (41, dest)],
            [(41, dest), (40, 41)],
            [(None, dest)],
            [("40", dest)],
            [(True, dest)],
        ):
            with self.subTest(edges=edges):
                for source, target in edges:
                    self.merge(source, target)
                with self.assertRaisesMessage(Blocked, "invalid_merge_chain"):
                    self.run_action()
                self.bill.billinglog_set.filter(event=core.BillingEvent.MERGED).delete()
        other = Billing.objects.create(pk=43, plan=self.plan)
        self.merge(40, dest)
        self.merge(40, other.pk, destination=other)
        with self.assertRaisesMessage(Blocked, "invalid_merge_chain"):
            self.run_action()

    def test_merge_ownership(self):
        self.merge(40, self.bill.pk)
        payment = self.purchase(40)
        for tag in (41, True, 40.0):
            Payment.objects.update(extra={"billing": tag})
            with (
                self.subTest(tag=tag),
                self.assertRaisesMessage(Blocked, "payer_conflict"),
            ):
                self.run_action()
        Payment.objects.update(extra={"billing": 40, "hosted_checkout": True})
        with self.assertRaisesMessage(Blocked, "ownership_conflict"):
            self.run_action()
        other = Customer.objects.create(origin=get_origin(), user_id=-1)
        Payment.objects.update(customer=other, extra=payment.extra)
        with self.assertRaisesMessage(Blocked, "payer_conflict"):
            self.run_action()
        Payment.objects.update(customer=self.customer)
        self.run_action()
        self.sync()
        Payment.objects.update(extra={"billing": 41})
        with self.assertRaises(EntitlementError):
            apply_entitlement(snapshot(self.bill))
        self.assertEqual(authority(self.bill), Authority.RESERVED)

    def test_merge_source_history(self):
        source = Billing.objects.create(
            pk=40, plan=self.plan, state=Billing.STATE_TERMINATED
        )
        self.merge(source.pk, self.bill.pk)
        attempt = Payment.objects.create(
            customer=self.customer,
            state=Payment.REJECTED,
            amount=10,
            extra={"billing": source.pk},
        )
        Billing.objects.filter(pk=source.pk).update(payment={"all": [str(attempt.pk)]})
        with self.assertRaisesMessage(Blocked, "source_has_remaining_history"):
            self.run_action()
        Billing.objects.filter(pk=source.pk).update(payment={})
        source.billinglog_set.create(
            event=core.BillingEvent.PAYMENT_REJECTED,
            details={"payment_id": str(attempt.pk)},
            user=self.user,
        )
        self.assertEqual(self.run_action(apply=False), "would_reserve")
        Payment.objects.update(state=Payment.PROCESSED)
        with self.assertRaisesMessage(Blocked, "source_has_remaining_history"):
            self.run_action()

    def test_merge_source_obligations(self):
        self.merge(40, 41)
        self.merge(41, self.bill.pk)
        payment = self.purchase(40)
        attempt = Payment.objects.create(
            customer=self.customer, amount=10, extra={"billing": "41"}
        )
        for state in (Payment.NEW, Payment.PENDING, Payment.ACCEPTED):
            Payment.objects.filter(pk=attempt.pk).update(state=state)
            with (
                self.subTest(state=state),
                self.assertRaisesMessage(Blocked, "outstanding_payment"),
            ):
                self.run_action()
        attempt.state = Payment.CANCELLED
        attempt.backend = "thepay2-card"
        attempt.repeat = payment
        attempt.details = {"recurring_attempt": True}
        attempt.save()
        with self.assertRaisesMessage(Blocked, "outstanding_payment"):
            self.run_action()
        attempt.details = {
            "recurring_attempt": True,
            "response": {"state": "cancelled"},
        }
        attempt.save()
        self.run_action()
        self.sync()
        attempt.extra["hosted_reconciliation_required"] = True
        attempt.save()
        with self.assertRaises(EntitlementError):
            apply_entitlement(snapshot(self.bill))
        with self.assertRaisesMessage(Blocked, "outstanding_payment"):
            self.run_action("release")
        self.assertEqual(authority(self.bill), Authority.RESERVED)


@override_settings(**CONFIG)
class ConcurrentCheckoutTest(CheckoutFixture, TransactionTestCase):
    databases = "__all__"

    def test_merge_lower_source(self):
        self.race_merge(40)

    def test_merge_higher_source(self):
        self.race_merge(43)

    def race_merge(self, source_id):
        self.setup_checkout(billing_id=42)
        source = Billing.objects.create(pk=source_id, plan=self.plan)
        Payment.objects.create(
            customer=self.customer,
            state=Payment.PENDING,
            amount=10,
            extra={"billing": source.pk},
        )
        discovered = Event()
        committed = Event()
        observations = []

        def discover(pk):
            result = candidate_sources(pk)
            observations.append(result)
            if not discovered.is_set():
                discovered.set()
                self.assertTrue(committed.wait(10))
            return result

        def reserve():
            try:
                with self.assertRaisesMessage(Blocked, "outstanding_payment"):
                    self.run_action()
            finally:
                connections.close_all()

        with (
            patch(
                "wlhosted.integrations.checkout.candidate_sources", side_effect=discover
            ),
            ThreadPoolExecutor(max_workers=1) as pool,
        ):
            future = pool.submit(reserve)
            try:
                self.assertTrue(discovered.wait(10))
                merge_billings(source, self.bill, self.user)
                self.run_action("register")
            finally:
                committed.set()
            future.result(timeout=15)
        self.assertEqual(
            observations[:4], [set(), {source_id}, {source_id}, {source_id}]
        )
        self.assertFalse(CheckoutReservation.objects.exists())

    def test_concurrent_recovery(self):
        self.setup_checkout()
        self.run_action()
        self.sync()
        self.post.side_effect = [(200, PREFLIGHT), RetrySnapshot("unknown")]
        with self.assertRaises(RetrySnapshot):
            self.run_action("release")
        barrier = Barrier(2)

        def resolve(payload):
            barrier.wait(timeout=10)
            return resolution(payload, "rejected")

        def recover():
            try:
                return self.run_action("recover")
            finally:
                connections.close_all()

        self.post.side_effect = resolve
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(recover) for _ in range(2)]
            for future in results:
                self.assertEqual(future.result(timeout=20), "release_rejected")
        self.assertEqual(
            CheckoutAudit.objects.filter(action="release_rejected").count(), 1
        )
        self.assertEqual(authority(self.bill), Authority.RESERVED)

    def test_release_preflight(self):
        self.setup_checkout()
        self.run_action()
        self.sync()
        attempt = Payment.objects.create(
            customer=self.customer,
            amount=10,
            state=Payment.REJECTED,
            extra={"billing": self.bill.pk},
        )
        state = BillingSyncState.objects.get(pk=self.bill.pk)

        def change():
            try:
                with transaction.atomic(), transaction.atomic(using="payments_db"):
                    for model in (Billing, CheckoutReservation, BillingSyncState):
                        model.objects.select_for_update(nowait=True).get(
                            pk=self.bill.pk
                        )
                    payment = Payment.objects.select_for_update(nowait=True).get(
                        pk=attempt.pk
                    )
                    payment.state = Payment.ACCEPTED
                    payment.save(update_fields=["state"])
            finally:
                connections.close_all()

        def preflight(payload):
            self.assertEqual(
                payload,
                {
                    "check_checkout_release": {
                        "billing": self.bill.pk,
                        "customer_id": self.customer.pk,
                        "service_id": 123,
                        "workspace_id": str(self.bill.workspace_id),
                        "reserved_at": state.payload["snapshot_at"],
                    }
                },
            )
            for alias in ("default", "payments_db"):
                self.assertFalse(connections[alias].in_atomic_block)
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(change).result(timeout=10)
            return 200, PREFLIGHT

        self.post.reset_mock()
        self.post.side_effect = preflight
        with self.assertRaisesMessage(Blocked, "outstanding_payment"):
            self.run_action("release")
        self.post.assert_called_once()
        self.assertIsNone(CheckoutReservation.objects.get().release_id)
        self.assertFalse(
            CheckoutAudit.objects.filter(action="release_requested").exists()
        )

    def test_competing_releases(self):
        self.setup_checkout()
        self.run_action()
        self.sync()
        barrier = Barrier(2)
        release_ids = []

        def respond(payload):
            if "check_checkout_release" in payload:
                barrier.wait(timeout=10)
                return 200, PREFLIGHT
            if "resolve_checkout_release" in payload:
                return 409, {}
            release_ids.append(payload["release_checkout"]["release_id"])
            return 409, {"error": "checkout_authority_conflict"}

        def release():
            try:
                with self.assertRaises(SnapshotError):
                    self.run_action("release")
            finally:
                connections.close_all()

        self.post.side_effect = respond
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(release) for _ in range(2)]
            for job in jobs:
                job.result(timeout=20)
        lock = CheckoutReservation.objects.get()
        self.assertIsNotNone(lock.release_id)
        self.assertEqual(release_ids, [str(lock.release_id)] * 2)
        self.assertEqual(
            CheckoutAudit.objects.filter(action="release_requested").count(), 1
        )
        self.assertFalse(self.form().is_valid())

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

    def rejection(self):
        self.setup_checkout()
        self.client.force_login(self.user)
        return Payment.objects.create(
            customer=self.customer,
            state=Payment.REJECTED,
            amount=10,
            extra={
                "billing": self.bill.pk,
                "hosted_purchaser": self.user.pk,
                "period": "m",
            },
            details={"reject_reason": "Declined"},
        )

    def reject(self, payment, browser):
        if browser:
            return self.client.get(
                reverse("create-billing"), {"payment": str(payment.pk)}
            )
        pending_payments()
        return None

    def rejection_waiter(self, payment, browser, waiting):
        def observe(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and Billing._meta.db_table in sql:
                waiting.set()
            return execute(sql, params, many, context)

        try:
            with connections["default"].execute_wrapper(observe):
                self.reject(payment, browser)
        finally:
            connections.close_all()

    def race_rejection(self, *, browser):
        payment = self.rejection()
        waiting = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Billing.objects.select_for_update().get(pk=self.bill.pk)
                future = pool.submit(self.rejection_waiter, payment, browser, waiting)
                self.assertTrue(waiting.wait(timeout=10))
                # Both the reservation and its payment lock must be available
                # while the rejection waits for the Hosted billing.
                with transaction.atomic(using="payments_db"):
                    Payment.objects.select_for_update(nowait=True).get(pk=payment.pk)
                self.assertEqual(self.run_action(), "reserved")
            future.result(timeout=15)
        payment.refresh_from_db()
        self.assertTrue(payment.extra["billing_rejection_logged"])
        self.assertEqual(
            self.bill.billinglog_set.filter(
                event=core.BillingEvent.PAYMENT_REJECTED
            ).count(),
            1,
        )
        self.assertEqual(authority(self.bill), Authority.RESERVED)

    def test_worker_rejection_during_reservation(self):
        self.race_rejection(browser=False)

    def test_browser_rejection_during_reservation(self):
        self.race_rejection(browser=True)

    def test_concurrent_rejections(self):
        payment = self.rejection()
        barrier = Barrier(2)

        def run(browser):
            try:
                barrier.wait(timeout=10)
                self.reject(payment, browser)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(run, [False, True], timeout=20))
        self.assertEqual(
            self.bill.billinglog_set.filter(
                event=core.BillingEvent.PAYMENT_REJECTED
            ).count(),
            1,
        )
        payment.refresh_from_db()
        self.assertTrue(payment.extra["billing_rejection_logged"])

    def test_rejection_changed_while_waiting(self):
        payment = self.rejection()
        other = Customer.objects.create(origin=get_origin(), user_id=-1)
        for changes in (
            {"state": Payment.ACCEPTED},
            {"extra": {"billing": self.bill.pk + 1}},
            {
                "extra": {
                    "hosted_checkout": True,
                    "hosted_billing": self.bill.pk,
                    "service": 123,
                }
            },
            {"customer_id": other.pk},
        ):
            waiting = Event()
            with (
                self.subTest(changes=changes),
                ThreadPoolExecutor(max_workers=1) as pool,
            ):
                with transaction.atomic():
                    Billing.objects.select_for_update().get(pk=self.bill.pk)
                    future = pool.submit(self.rejection_waiter, payment, True, waiting)
                    self.assertTrue(waiting.wait(timeout=10))
                    with transaction.atomic(using="payments_db"):
                        Payment.objects.select_for_update(nowait=True).get(
                            pk=payment.pk
                        )
                        Payment.objects.filter(pk=payment.pk).update(**changes)
                future.result(timeout=15)
                self.assertNotIn(
                    "billing_rejection_logged", Payment.objects.get().extra
                )
                self.assertFalse(
                    self.bill.billinglog_set.filter(
                        event=core.BillingEvent.PAYMENT_REJECTED
                    ).exists()
                )
                payment.save()

    def test_rejection_marker_failure(self):
        payment = self.rejection()
        with (
            patch.object(Payment, "save", side_effect=RuntimeError("lost marker")),
            self.assertRaisesMessage(RuntimeError, "lost marker"),
        ):
            pending_payments()
        payment.refresh_from_db()
        self.assertNotIn("billing_rejection_logged", payment.extra)
        logs = self.bill.billinglog_set.filter(event=core.BillingEvent.PAYMENT_REJECTED)
        self.assertEqual(logs.count(), 1)
        pending_payments()
        payment.refresh_from_db()
        self.assertTrue(payment.extra["billing_rejection_logged"])
        self.assertEqual(logs.count(), 1)

    def test_settlement_waits_for_customer_change(self):
        self.setup_checkout()
        form = self.form()
        self.assertTrue(form.is_valid())
        payment = form.create_payment(self.user)
        Payment.objects.filter(pk=payment.pk).update(state=Payment.ACCEPTED)
        other = Customer.objects.create(origin=get_origin(), user_id=-1)
        waiting = Event()

        def observe(execute, sql, params, many, context):
            if "FOR UPDATE" in sql and BillingSyncState._meta.db_table in sql:
                waiting.set()
            return execute(sql, params, many, context)

        def worker():
            try:
                with connections["default"].execute_wrapper(observe):
                    pending_payments()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                BillingSyncState.objects.filter(pk=self.bill.pk).update(
                    customer_id=other.pk
                )
                future = pool.submit(worker)
                self.assertTrue(waiting.wait(timeout=10))
                with transaction.atomic(using="payments_db"):
                    Payment.objects.select_for_update(nowait=True).get(pk=payment.pk)
            future.result(timeout=15)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertTrue(payment.extra["hosted_reconciliation_required"])
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(HostedSettlement.objects.exists())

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


@unittest.skipUnless(
    os.environ.get("HOSTED_RELEASE_CONTRACT"), "Requires website exchanges"
)
class WebsiteContractTest(unittest.TestCase):
    def test_release(self):
        path = Path(os.environ["HOSTED_RELEASE_CONTRACT"])
        preflight, *exchanges = json.loads(path.read_text(encoding="utf-8"))
        action, identity, status, response = preflight
        stamp = datetime.fromisoformat(identity["reserved_at"])
        candidate = ReleaseCandidate(
            identity["billing"],
            identity["service_id"],
            identity["customer_id"],
            UUID(identity["workspace_id"]),
            stamp,
            stamp,
        )
        with patch(
            "wlhosted.integrations.snapshots.post_snapshot",
            return_value=(status, response),
        ) as post:
            verify_release(candidate)
            post.assert_called_once_with({action: identity})

        lock = CheckoutReservation(
            billing_id=candidate.billing,
            service_id=candidate.service,
            customer_id=candidate.customer,
            workspace_id=candidate.workspace,
            release_snapshot_at=stamp,
            release_id=UUID(exchanges[0][1]["release_id"]),
        )
        decisions = []
        for action, request, status, response in exchanges:
            resolve = action == "resolve_checkout_release"
            snapshot = request["snapshot"]
            state = BillingSyncState(
                billing_id=candidate.billing,
                customer_id=candidate.customer,
                service_id=candidate.service,
                snapshot_at=datetime.fromisoformat(snapshot["snapshot_at"]),
                payload={
                    **snapshot,
                    "deleted": False,
                    "website_checkout_service": candidate.service,
                },
            )
            with patch(
                "wlhosted.integrations.snapshots.post_snapshot",
                return_value=(status, response),
            ) as post:
                decision = send_release(state, lock, resolve=resolve)
                post.assert_called_once_with({action: request})
                decisions.append((resolve, decision))
        self.assertCountEqual(
            decisions,
            [
                (True, "rejected"),
                (True, "activated"),
                (True, "published"),
                (False, "released"),
                (False, "released"),
                (True, "released"),
            ],
        )
