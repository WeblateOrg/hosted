# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.core.signing import dumps
from django.db import OperationalError, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from weblate.billing.models import Billing, BillingEvent, Invoice, Plan
from weblate.billing.tasks import remove_single_billing, schedule_removal
from weblate.trans.models import Project

from wlhosted.integrations.cutover import inventory
from wlhosted.integrations.forms import BillingForm
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    add_billing_owner,
    get_billing_owners,
    purchasable_billings,
)
from wlhosted.integrations.tasks import pending_payments, recurring_payments
from wlhosted.integrations.tests import TEST_PAYMENT_SECRET, create_test_user
from wlhosted.integrations.utils import get_origin
from wlhosted.integrations.views import can_access_payment
from wlhosted.payments.models import Customer, Payment


def snapshot(billing: Billing) -> dict:
    return {
        "version": 1,
        "billing": billing.pk,
        "service": 123,
        "subscription": 456,
        "revision": 17,
        "plan": "40k",
        "state": "active",
        "paid_until": (timezone.now() + timedelta(days=30)).isoformat(),
    }


def signed(payload: object, salt: str = "weblate.hosted.entitlement") -> dict[str, str]:
    return {"payload": dumps(payload, key=TEST_PAYMENT_SECRET, salt=salt)}


@override_settings(
    PAYMENT_SECRET=TEST_PAYMENT_SECRET,
    PAYMENT_ENTITLEMENT_ENABLED=True,
    BILLING_GRACE_PERIOD=5,
)
class EntitlementTest(TestCase):
    databases = "__all__"

    def setUp(self) -> None:
        self.url = reverse("hosted-api-entitlements")
        self.plan = Plan.objects.create(name="40k", slug="40k", price=10)
        self.billing = Billing.objects.create(
            plan=self.plan,
            state=Billing.STATE_TRIAL,
            expiry=timezone.now() + timedelta(days=2),
        )
        self.payload = snapshot(self.billing)

    def deliver(self, status: int = 200, **changes: object) -> dict:
        response = self.client.post(self.url, signed({**self.payload, **changes}))
        self.assertEqual(response.status_code, status, response.content)
        self.billing.refresh_from_db()
        return response.json()

    def test_apply_and_replay(self) -> None:
        owner = create_test_user()
        add_billing_owner(self.billing, owner)
        workspace = self.billing.workspace_id
        today = timezone.localdate()
        invoice = Invoice.objects.create(
            billing=self.billing,
            start=today - timedelta(days=90),
            end=today - timedelta(days=60),
            amount=5,
        )
        history = {"all": ["historical"], "recurring": "historical"}
        self.billing.payment = history
        self.billing.save(update_fields=["payment"])
        with (
            self.settings(PAYMENT_SNAPSHOT_ENABLED=True),
            self.captureOnCommitCallbacks() as callbacks,
        ):
            self.assertEqual(
                self.deliver(),
                {
                    "billing": self.billing.pk,
                    "service": 123,
                    "revision": 17,
                    "status": "applied",
                },
            )
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(self.billing.workspace_id, workspace)
        self.assertEqual(list(get_billing_owners(self.billing)), [owner])
        self.assertEqual(self.billing.payment_mode, Billing.PaymentMode.EXTERNAL)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertIsNone(self.billing.expiry)
        self.assertTrue(self.billing.paid)
        self.assertEqual(
            self.billing.external_paid_until,
            datetime.fromisoformat(self.payload["paid_until"]),
        )
        state = BillingEntitlementState.objects.get()
        self.assertEqual(state.payload, self.payload)
        self.assertEqual(state.service_id, 123)
        self.assertEqual(state.subscription_id, 456)
        with (
            self.settings(PAYMENT_SNAPSHOT_ENABLED=True),
            self.captureOnCommitCallbacks() as callbacks,
        ):
            self.assertEqual(self.deliver()["status"], "unchanged")
        self.assertEqual(callbacks, [])
        self.assertEqual(
            BillingEntitlementState.objects.get().applied_at, state.applied_at
        )
        self.assertEqual(self.billing.payment, history)
        self.assertEqual(list(Invoice.objects.all()), [invoice])
        self.assertFalse(Customer.objects.exists())
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(
            self.billing.billinglog_set.filter(event=BillingEvent.PAYMENT).exists()
        )

    def test_renewal_without_outgoing_changes(self) -> None:
        self.deliver()
        until = (timezone.now() + timedelta(days=60)).isoformat().replace("+00:00", "Z")
        with (
            self.settings(PAYMENT_SNAPSHOT_ENABLED=True),
            self.captureOnCommitCallbacks() as callbacks,
        ):
            self.deliver(revision=18, paid_until=until)
        self.assertEqual(
            self.billing.external_paid_until, datetime.fromisoformat(until)
        )
        self.assertEqual(callbacks, [])

    def test_checkout_excludes_external_billing(self) -> None:
        owner = create_test_user()
        self.client.force_login(owner)
        local = Billing.objects.create(plan=self.plan, state=Billing.STATE_TRIAL)
        customer = Customer.objects.create(origin=get_origin(), user_id=owner.pk)
        for bill in (local, self.billing):
            add_billing_owner(bill, owner)
            BillingSyncState.objects.create(pk=bill.pk, customer_id=customer.pk)
        payment = Payment.objects.create(
            customer=customer, amount=10, extra={"billing": self.billing.pk}
        )
        self.deliver()
        url = reverse("create-billing")
        for snapshots in (False, True):
            with (
                self.subTest(snapshots=snapshots),
                self.settings(
                    PAYMENT_SNAPSHOT_ENABLED=snapshots,
                    PAYMENT_ENTITLEMENT_ENABLED=False,
                ),
            ):
                self.assertEqual(list(purchasable_billings(owner)), [local])
                self.assertTrue(can_access_payment(owner, payment))
                self.assertEqual(self.client.get(url).context["billing"], local)
                response = self.client.get(
                    url, {"billing": self.billing.pk, "upgrade": 1}
                )
                self.assertNotContains(response, "billing-buttons")
                self.assertRedirects(
                    self.client.get(url, {"payment": str(payment.pk)}),
                    reverse("billing"),
                    fetch_redirect_response=False,
                )
                params: dict[str, int | str] = {
                    "billing": self.billing.pk,
                    "plan": self.plan.pk,
                    "period": "m",
                }
                before = Payment.objects.count()
                initiated = local.billinglog_set.filter(
                    event=BillingEvent.PAYMENT_INITIATED
                )
                previous = initiated.count()
                conflicting = reverse(
                    "create-billing",
                    query={
                        "billing": local.pk,
                        "plan": self.plan.pk,
                        "period": "m",
                        "do": 1,
                        "upgrade": 1,
                    },
                )
                for response in (
                    self.client.post(url, params),
                    self.client.post(conflicting, params),
                    self.client.get(url, {**params, "do": 1}),
                ):
                    self.assertEqual(response.status_code, 200)
                    self.assertIsNone(response.context["billing"])
                    error = response.context["form"].errors["billing"][0]
                    self.assertContains(response, error, count=1)
                    self.assertContains(response, f'<option value="{local.pk}">')
                    self.assertNotContains(response, "billing-buttons")
                    self.assertNotContains(response, 'type="hidden" name="billing"')
                self.assertEqual(Payment.objects.count(), before)
                self.assertEqual(Customer.objects.count(), 1)
                self.assertFalse(Invoice.objects.exists())
                self.assertEqual(initiated.count(), previous)
                self.assertFalse(
                    self.billing.billinglog_set.filter(
                        event=BillingEvent.PAYMENT_INITIATED
                    ).exists()
                )
                self.client.post(url, {**params, "billing": local.pk})
                self.assertEqual(Payment.objects.count(), before + 1)
        payment.state = Payment.PROCESSED
        payment.save()
        self.assertRedirects(
            self.client.get(url, {"payment": str(payment.pk)}),
            reverse("billing"),
            fetch_redirect_response=False,
        )

    def test_conversion_after_form_validation(self) -> None:
        owner = create_test_user()
        add_billing_owner(self.billing, owner)
        customer = Customer.objects.create(origin=get_origin(), user_id=owner.pk)
        BillingSyncState.objects.create(pk=self.billing.pk, customer_id=customer.pk)
        params = {"billing": self.billing.pk, "plan": self.plan.pk, "period": "m"}
        forms = {}
        for snapshots in (False, True):
            with self.settings(PAYMENT_SNAPSHOT_ENABLED=snapshots):
                form = BillingForm(owner, params)
                self.assertTrue(form.is_valid(), form.errors)
                forms[snapshots] = form
        self.deliver()
        for snapshots, form in forms.items():
            with (
                self.settings(PAYMENT_SNAPSHOT_ENABLED=snapshots),
                self.assertRaises(ValidationError),
            ):
                form.create_payment(owner)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(
            self.billing.billinglog_set.filter(
                event=BillingEvent.PAYMENT_INITIATED
            ).exists()
        )

    def test_paid_after_conversion(self) -> None:
        owner = create_test_user()
        self.client.force_login(owner)
        add_billing_owner(self.billing, owner)
        url = reverse("create-billing")
        self.client.post(
            url, {"billing": self.billing.pk, "plan": self.plan.pk, "period": "m"}
        )
        payment = Payment.objects.get()
        extra = payment.extra.copy()
        Plan.objects.create(name="160k", slug="160k", price=40)
        self.deliver(plan="160k")
        before = Billing.objects.values().get()
        payment.state = Payment.ACCEPTED
        payment.save()
        with self.assertLogs("wlhosted.integrations.models", level="WARNING") as logs:
            for _ in range(2):
                response = self.client.get(url, {"payment": str(payment.pk)})
                self.assertRedirects(
                    response, reverse("billing"), fetch_redirect_response=False
                )
                notices = [str(m) for m in get_messages(response.wsgi_request)]
                self.assertIn("needs review", " ".join(notices))
                self.assertNotIn("now active", " ".join(notices))
        self.assertEqual(len(logs.records), 1)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.assertEqual(
            payment.extra, {**extra, "hosted_reconciliation_required": True}
        )
        with patch("wlhosted.integrations.tasks.handle_received_payment") as settle:
            pending_payments()
            settle.assert_not_called()
        self.assertEqual(Billing.objects.values().get(), before)
        self.assertEqual(self.deliver(plan="160k")["status"], "unchanged")
        self.assertFalse(Invoice.objects.exists())
        self.assertFalse(
            self.billing.billinglog_set.filter(event=BillingEvent.PAYMENT).exists()
        )

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    def test_late_renewal_and_deleted_plan(self) -> None:
        customer = Customer.objects.create(origin=get_origin(), user_id=-1)
        BillingSyncState.objects.create(pk=self.billing.pk, customer_id=customer.pk)
        self.deliver(
            state="expired",
            paid_until=(timezone.now() - timedelta(days=30)).isoformat(),
        )
        schedule_removal()
        self.billing.refresh_from_db()
        self.assertIsNotNone(self.billing.removal)
        before = Billing.objects.values().get()
        original = Payment.objects.create(
            customer=customer, amount=10, state=Payment.PROCESSED
        )
        for repeat, plan in ((original, None), (None, self.plan.pk + 100)):
            Payment.objects.create(
                customer=customer,
                amount=10,
                state=Payment.ACCEPTED,
                repeat=repeat,
                extra={"billing": self.billing.pk, "plan": plan, "period": "m"},
            )
        with patch("wlhosted.integrations.tasks.notify_paid_removal.delay") as notify:
            pending_payments()
            notify.assert_not_called()
        self.assertEqual(
            Payment.objects.filter(
                state=Payment.ACCEPTED, extra__hosted_reconciliation_required=True
            ).count(),
            2,
        )
        outstanding = inventory()["outstanding"]
        self.assertEqual(len(outstanding), 2)
        for row in outstanding:
            self.assertIs(row["reconciliation_required"], True)
            self.assertEqual(row["billing"], self.billing.pk)
        self.assertEqual(Billing.objects.values().get(), before)
        self.assertFalse(Invoice.objects.exists())

    def test_external_recurring_skipped(self) -> None:
        self.billing.payment = {"recurring": "historical"}
        self.billing.save(update_fields=["payment"])
        self.deliver()
        recurring_payments()
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(Invoice.objects.exists())

    def test_revisions(self) -> None:
        self.deliver()
        for changes, code in (
            ({"revision": 16}, "stale_revision"),
            ({"subscription": 999}, "revision_conflict"),
            ({"revision": 20, "service": 2}, "service_conflict"),
        ):
            with self.subTest(code):
                self.assertEqual(
                    self.deliver(409, **changes),
                    {"error": code, "current_revision": 17, "retryable": False},
                )
                self.assertEqual(
                    BillingEntitlementState.objects.get().payload, self.payload
                )
        with (
            self.settings(PAYMENT_SNAPSHOT_ENABLED=True),
            self.captureOnCommitCallbacks() as callbacks,
        ):
            self.assertEqual(
                self.deliver(revision=24, subscription=999)["status"], "applied"
            )
        self.assertEqual(callbacks, [])
        state = BillingEntitlementState.objects.get()
        self.assertEqual((state.revision, state.subscription_id), (24, 999))

    def test_revision_checks_survive_plan_rename(self) -> None:
        self.deliver()
        self.plan.slug = "renamed"
        self.plan.save(update_fields=["slug"])
        self.assertEqual(self.deliver(409)["error"], "entitlement_drift")
        self.assertEqual(self.deliver(409, revision=16)["error"], "stale_revision")
        self.assertEqual(self.deliver(409, plan="other")["error"], "revision_conflict")
        self.assertEqual(self.deliver(404, revision=18)["error"], "unknown_plan")
        self.assertEqual(BillingEntitlementState.objects.get().revision, 17)

    def test_replay_detects_drift(self) -> None:
        other = Plan.objects.create(name="Other", slug="other", price=30)
        self.deliver()
        changes: tuple[dict[str, object], ...] = (
            {"payment_mode": Billing.PaymentMode.LOCAL},
            {"plan": other},
            {"external_paid_until": None},
            {"state": Billing.STATE_TRIAL},
            {"state": Billing.STATE_TERMINATED},
        )
        for revision, change in enumerate(changes, start=17):
            with self.subTest(change=change):
                Billing.objects.filter(pk=self.billing.pk).update(**change)
                before = BillingEntitlementState.objects.values().get()
                with self.captureOnCommitCallbacks() as callbacks:
                    self.assertEqual(
                        self.deliver(409, revision=revision),
                        {
                            "error": "entitlement_drift",
                            "retryable": False,
                            "current_revision": revision,
                        },
                    )
                self.assertEqual(callbacks, [])
                self.assertEqual(BillingEntitlementState.objects.values().get(), before)
                self.assertTrue(
                    Billing.objects.filter(pk=self.billing.pk, **change).exists()
                )
                self.deliver(revision=revision + 1)
                self.assertEqual(
                    self.deliver(revision=revision + 1)["status"], "unchanged"
                )

    def test_replay_after_expiry_requires_removal_evidence(self) -> None:
        self.payload.update(
            state="expired",
            paid_until=(timezone.now() - timedelta(days=30)).isoformat(),
        )
        self.billing.billinglog_set.create(event=BillingEvent.REMOVED)
        self.deliver()
        schedule_removal()
        self.assertEqual(self.deliver()["status"], "unchanged")
        Billing.objects.filter(pk=self.billing.pk).update(
            state=Billing.STATE_TERMINATED
        )
        self.assertEqual(self.deliver(409)["error"], "entitlement_drift")

    def test_free_plan(self) -> None:
        Plan.objects.create(name="Libre", slug="libre")
        for state in ("active", "expired", "terminated"):
            with self.subTest(state=state):
                until = None if state == "terminated" else self.payload["paid_until"]
                self.assertEqual(
                    self.deliver(400, plan="libre", state=state, paid_until=until),
                    {"error": "free_plan", "retryable": False},
                )
        self.assertFalse(BillingEntitlementState.objects.exists())
        self.assertEqual(self.billing.payment_mode, Billing.PaymentMode.LOCAL)
        self.deliver()
        self.plan.price = 0
        self.plan.save(update_fields=["price"])
        self.assertEqual(self.deliver(409)["error"], "entitlement_drift")
        self.assertEqual(self.deliver(400, revision=18)["error"], "free_plan")
        self.assertEqual(BillingEntitlementState.objects.get().revision, 17)

    def test_plan_change(self) -> None:
        for name in ("first", "second"):
            self.billing.add_project(Project.objects.create(name=name, slug=name))
        small = Plan.objects.create(
            name="Small", slug="small", price=5, limit_projects=1
        )
        self.deliver(plan="small")
        self.assertEqual(self.billing.plan, small)
        self.assertFalse(self.billing.in_limits)
        self.deliver(plan="small", revision=18)
        self.assertEqual(
            self.billing.billinglog_set.filter(event=BillingEvent.PLAN_CHANGED).count(),
            1,
        )
        self.deliver(revision=19)
        self.assertTrue(self.billing.in_limits)

    def test_expiry_and_renewal(self) -> None:
        now = timezone.now()
        self.deliver(state="expired", paid_until=(now - timedelta(days=2)).isoformat())
        self.assertTrue(self.billing.paid)
        self.assertFalse(self.billing.check_payment_status(now=True))
        schedule_removal()
        self.billing.refresh_from_db()
        self.assertIsNone(self.billing.removal)
        self.deliver(
            state="expired",
            revision=18,
            paid_until=(now - timedelta(days=10)).isoformat(),
        )
        self.assertFalse(self.billing.paid)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertIsNone(self.billing.removal)
        schedule_removal()
        self.billing.refresh_from_db()
        self.assertIsNotNone(self.billing.removal)
        self.deliver(revision=19)
        self.assertTrue(self.billing.paid)
        self.assertIsNone(self.billing.removal)

    def test_termination_reactivation(self) -> None:
        self.deliver(
            state="expired",
            paid_until=(timezone.now() - timedelta(days=10)).isoformat(),
        )
        schedule_removal()
        for revision in (18, 18, 19):
            self.deliver(state="terminated", revision=revision, paid_until=None)
            self.assertTrue(self.billing.is_terminated)
            self.assertIsNone(self.billing.removal)
            self.assertIsNone(self.billing.external_paid_until)
            self.assertFalse(self.billing.paid)
        self.assertEqual(
            self.billing.billinglog_set.filter(event=BillingEvent.TERMINATED).count(), 1
        )
        self.deliver(revision=20)
        self.assertTrue(self.billing.paid)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)

    def test_queued_removal_rechecks_deadline(self) -> None:
        project = Project.objects.create(name="Project", slug="project")
        self.billing.add_project(project)
        expired = (timezone.now() - timedelta(days=30)).isoformat()
        self.deliver(state="expired", paid_until=expired)
        due = timezone.now() - timedelta(days=1)
        self.billing.removal = due
        self.billing.save(update_fields=["removal"])
        self.deliver(revision=18, state="terminated", paid_until=None)
        with (
            patch("weblate.billing.tasks.create_project_backup") as backup,
            patch("weblate.billing.tasks.project_removal.delay") as remove,
        ):
            remove_single_billing(self.billing.pk)
            self.deliver(revision=19, state="expired", paid_until=expired)
            schedule_removal()
            remove_single_billing(self.billing.pk)
            backup.assert_not_called()
            remove.assert_not_called()
            self.billing.removal = due
            self.billing.save(update_fields=["removal"])
            remove_single_billing(self.billing.pk)
            backup.assert_called_once_with(project.pk)
            remove.assert_called_once_with(project.pk, None, backup=False)
        self.assertEqual(
            self.deliver(revision=19, state="expired", paid_until=expired)["status"],
            "unchanged",
        )
        self.assertTrue(self.billing.is_terminated)

    def test_merge_history_retry(self) -> None:
        with patch(
            "wlhosted.integrations.checkout.candidate_sources",
            side_effect=[set(), {42}] * 3,
        ):
            self.assertEqual(
                self.deliver(503),
                {"error": "merge_history_changed", "retryable": True},
            )
        self.assertFalse(BillingEntitlementState.objects.exists())
        self.assertEqual(self.billing.payment_mode, Billing.PaymentMode.LOCAL)
        self.assertEqual(self.deliver()["status"], "applied")

    def test_rollback(self) -> None:
        self.deliver()
        with (
            patch.object(BillingEntitlementState, "save", side_effect=OperationalError),
            self.assertLogs("wlhosted.integrations.views"),
        ):
            self.assertEqual(
                self.deliver(503, revision=18, state="terminated", paid_until=None),
                {"error": "application_failed", "retryable": True},
            )
        self.assertEqual(BillingEntitlementState.objects.get().payload, self.payload)
        self.assertEqual(self.billing.state, Billing.STATE_ACTIVE)
        self.assertFalse(
            self.billing.billinglog_set.filter(event=BillingEvent.TERMINATED).exists()
        )
        self.deliver(revision=18, state="terminated", paid_until=None)

    def test_validation(self) -> None:
        invalid: tuple[dict[str, object], ...] = (
            {"version": 2},
            {"version": True},
            {"service": False},
            {"subscription": 0},
            {"revision": -1},
            {"revision": 0},
            {"revision": 2**63},
            {"billing": "1"},
            {"plan": []},
            {"state": "trial"},
            {"state": []},
            {"paid_until": None},
            {"state": "terminated"},
            {"plan": "\ud800"},
            {"paid_until": "2027-01-15T00:00:00+00:60"},
            {"paid_until": "2027-01-15\x0000:00:00Z"},
            {"paid_until": False},
            {"paid_until": "2026-01-01T00:00:00"},
            {"paid_until": "invalid"},
            {"extra": 1},
        )
        for changes in invalid:
            with self.subTest(changes):
                self.assertFalse(self.deliver(400, **changes)["retryable"])
        payload: object
        for payload in (
            [],
            {k: v for k, v in self.payload.items() if k != "paid_until"},
        ):
            self.assertEqual(
                self.client.post(self.url, signed(payload)).json()["error"],
                "invalid_payload",
            )
        self.assertEqual(self.deliver(404, plan="missing")["error"], "unknown_plan")
        self.assertEqual(
            self.deliver(404, billing=self.billing.pk + 1)["error"], "unknown_billing"
        )
        self.assertEqual(Billing.objects.count(), 1)
        self.assertEqual(Plan.objects.count(), 1)
        self.assertEqual(self.billing.payment_mode, Billing.PaymentMode.LOCAL)
        self.assertFalse(BillingEntitlementState.objects.exists())

    def test_deleted(self) -> None:
        self.deliver()
        self.billing.delete()
        response = self.client.post(self.url, signed(self.payload))
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "unknown_billing")
        self.assertFalse(Billing.objects.exists())

    def test_authentication(self) -> None:
        self.assertEqual(self.client.get(self.url).status_code, 405)
        with patch("django.core.signing.time.time", return_value=1):
            expired = signed(self.payload)
        for data in (
            {},
            {"payload": "invalid"},
            signed(self.payload, "weblate.hosted"),
            expired,
        ):
            response = self.client.post(self.url, data)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()["error"], "invalid_signature")
        with self.settings(
            SECRET_KEY_FALLBACKS=[TEST_PAYMENT_SECRET],
            PAYMENT_SECRET=TEST_PAYMENT_SECRET + "-different",
        ):
            self.assertEqual(self.deliver(403)["error"], "invalid_signature")
        with self.settings(PAYMENT_SECRET=""):
            self.assertEqual(self.deliver(503)["error"], "not_configured")
        with self.settings(
            PAYMENT_ENTITLEMENT_ENABLED=False, PAYMENT_SNAPSHOT_ENABLED=True
        ):
            self.assertEqual(self.deliver(503)["error"], "entitlements_disabled")
        self.assertFalse(BillingEntitlementState.objects.exists())
        self.assertEqual(self.billing.payment_mode, Billing.PaymentMode.LOCAL)


@override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET, PAYMENT_ENTITLEMENT_ENABLED=True)
class ConcurrentEntitlementTest(TransactionTestCase):
    databases = "__all__"

    def test_concurrent_deliveries(self) -> None:
        plan = Plan.objects.create(name="40k", slug="40k", price=10)
        billing = Billing.objects.create(plan=plan)
        payload = snapshot(billing)
        barrier = Barrier(2)

        def worker(revision: int) -> dict:
            try:
                client = Client()
                data = signed({**payload, "revision": revision})
                barrier.wait(timeout=10)
                return client.post(reverse("hosted-api-entitlements"), data).json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, [17, 17], timeout=30))
            self.assertCountEqual(
                [result["status"] for result in results], ["applied", "unchanged"]
            )
            lower, higher = pool.map(worker, [18, 19], timeout=30)
        self.assertEqual(higher["status"], "applied")
        self.assertIn(
            lower.get("status", lower.get("error")), ("applied", "stale_revision")
        )
        self.assertEqual(BillingEntitlementState.objects.get().revision, 19)
