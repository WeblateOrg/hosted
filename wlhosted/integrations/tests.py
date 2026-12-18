#
# Copyright © Michal Čihař <michal@weblate.org>
#
# This file is part of Weblate <https://weblate.org/>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#

from __future__ import annotations

import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import sleep
from typing import TYPE_CHECKING
from unittest.mock import Mock, call, patch

import httpx2
from dateutil.relativedelta import relativedelta
from django.contrib.auth.hashers import make_password
from django.core import mail
from django.core.management import CommandError, call_command
from django.core.signing import dumps, loads
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext, override_settings
from django.urls import reverse
from django.utils import timezone
from weblate.accounts.models import AuditLog
from weblate.auth.models import Permission, Role, User
from weblate.billing.models import Billing, BillingEvent, Invoice, Plan
from weblate.billing.tasks import notify_expired
from weblate.lang.models import Language
from weblate.trans.models import Project

from wlhosted.integrations.billing_evidence import (
    billing_evidence,
    billing_registration,
)
from wlhosted.integrations.cutover import collect_inventory, recover
from wlhosted.integrations.forms import BillingForm, billing_customer
from wlhosted.integrations.models import (
    BillingSyncState,
    UserSyncState,
    add_billing_owner,
    checkout_billings,
    get_billing_owners,
    get_billing_payment,
    get_user_sync_payload,
    get_user_sync_profile,
    queue_user_sync,
    sync_billing_customer_name,
)
from wlhosted.integrations.snapshots import (
    RetrySnapshot,
    SnapshotError,
    capture,
    deliver,
)
from wlhosted.integrations.tasks import (
    capture_hosted_snapshot,
    notify_user_change,
    pending_payments,
    reconcile_hosted_billings,
    recurring_payments,
    send_hosted_snapshot,
    sync_customer_names,
    sync_hosted_billing,
)
from wlhosted.integrations.utils import get_origin
from wlhosted.integrations.views import (
    USER_ENSURE_RESPONSE_SALT,
    USER_ENSURE_SALT,
    USER_SYNC_RESPONSE_SALT,
    USER_SYNC_SALT,
    make_unique_username,
)
from wlhosted.payments.backends import get_backend
from wlhosted.payments.models import Customer, Payment

if TYPE_CHECKING:
    from datetime import datetime

TESTPASSWORD = make_password("testpassword")
TEST_PAYMENT_SECRET = "secret"  # noqa: S105


def create_test_user() -> User:
    return User.objects.create(
        username="testuser",
        email="weblate@example.org",
        password=TESTPASSWORD,
        full_name="Weblate Test",
    )


def capture_existing(billing_id: int) -> BillingSyncState:
    state = capture(billing_id)
    if state is None:
        raise AssertionError("Expected persisted billing snapshot")
    return state


def captured_at(state: BillingSyncState) -> datetime:
    if state.snapshot_at is None:
        raise AssertionError("Missing capture timestamp")
    return state.snapshot_at


class PaymentTest(TestCase):
    databases = "__all__"

    def setUp(self) -> None:
        Payment.objects.all().delete()
        Customer.objects.all().delete()
        self.user = create_test_user()
        self.client.login(
            username="testuser",
            password="testpassword",  # noqa: S106
        )
        self.plan_a = Plan.objects.create(
            name="Plan A", slug="plan-a", price=19, yearly_price=199, public=True
        )
        self.plan_b = Plan.objects.create(
            name="Plan B", slug="plan-b", price=49, yearly_price=499, public=True
        )
        self.plan_c = Plan.objects.create(
            name="Plan C", slug="plan-c", price=9, yearly_price=99, public=False
        )
        self.plan_d = Plan.objects.create(
            name="Plan D", slug="plan-d", price=0, yearly_price=0, public=True
        )

    @override_settings(PAYMENT_REDIRECT_URL="http://example.com/payment")
    def create_payment(self, **kwargs) -> None:
        params = {"plan": self.plan_a.id, "period": "y"}
        params.update(kwargs)
        response = self.client.post(reverse("create-billing"), params)
        self.assertRedirects(
            response, "http://example.com/payment", fetch_redirect_response=False
        )

    def create_trial(self):
        bill = Billing.objects.create(state=Billing.STATE_TRIAL, plan=self.plan_b)
        add_billing_owner(bill, self.user)
        project = Project.objects.create(name="Project", slug="project")
        bill.add_project(project)
        project.add_user(self.user)
        return bill

    @override_settings(
        PAYMENT_SNAPSHOT_ENABLED=True, PAYMENT_SECRET=TEST_PAYMENT_SECRET
    )
    @patch("wlhosted.integrations.tasks.send_hosted_snapshot.delay")
    @patch("wlhosted.integrations.snapshots.fetch_url")
    def test_trial_reconciliation(self, fetch: Mock, send: Mock) -> None:
        trial = self.create_trial()
        expired = Billing.objects.create(
            state=Billing.STATE_TERMINATED, plan=self.plan_b
        )
        ids = [trial.pk, expired.pk]
        fetch.return_value = httpx2.Response(
            200, json={"evidence": dict.fromkeys(map(str, ids), "none")}
        )
        sync_hosted_billing(ids)
        self.assertEqual(fetch.call_count, 1)
        self.assertFalse(BillingSyncState.objects.filter(pk__in=ids).exists())
        send.assert_not_called()

        fetch.return_value = httpx2.Response(503)
        with self.assertRaises(RetrySnapshot):
            sync_hosted_billing(ids)
        fetch.return_value = httpx2.Response(
            200, json={"evidence": dict.fromkeys(map(str, ids), "outstanding")}
        )
        with patch(
            "wlhosted.integrations.tasks.capture_hosted_snapshot.delay"
        ) as enqueue:
            sync_hosted_billing(ids)
            enqueue.assert_not_called()
        fetch.return_value = httpx2.Response(
            200,
            json={
                "evidence": {str(trial.pk): "history", str(expired.pk): "outstanding"}
            },
        )
        with patch(
            "wlhosted.integrations.tasks.capture_hosted_snapshot.delay"
        ) as enqueue:
            sync_hosted_billing(ids)
            enqueue.assert_called_once_with(trial.pk)
        capture_hosted_snapshot(trial.pk)
        send.assert_called_once_with(trial.pk)
        captured = BillingSyncState.objects.get(pk=trial.pk)
        self.assertEqual(captured.payload["registration"], "checkout")
        self.assertFalse(BillingSyncState.objects.filter(pk=expired.pk).exists())
        captured.payload.pop("registration")
        captured.save(update_fields=["payload"])
        with patch(
            "wlhosted.integrations.tasks.sync_hosted_billing.delay"
        ) as reclassify:
            send_hosted_snapshot(trial.pk)
            reclassify.assert_called_once_with(trial.pk)

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.snapshots.post_snapshot")
    def test_unlinked_deletion_acknowledgement(self, post: Mock) -> None:
        bill = self.create_trial()
        billing_id = bill.pk
        bill.delete()
        deleted = capture_existing(billing_id)
        post.return_value = (
            200,
            {"deleted": True, "snapshot_at": deleted.payload["snapshot_at"]},
        )
        acknowledgement = post.return_value[1]
        for field in ("customer_id", "service_id"):
            post.return_value = (200, {**acknowledgement, field: 42})
            with self.assertRaises(SnapshotError):
                deliver(deleted)
            deleted.refresh_from_db()
            self.assertIsNone(deleted.acknowledged_at)
        post.return_value = (200, acknowledgement)
        self.assertIsNone(deliver(deleted))
        self.assertEqual(post.call_args.args[0]["registration"], "if_present")
        deleted.refresh_from_db()
        self.assertEqual(deleted.acknowledged_at, deleted.snapshot_at)
        self.assertIsNone(deleted.customer_id)

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.snapshots.post_snapshot")
    def test_deletion_discovers_link(self, post: Mock) -> None:
        bill = self.create_trial()
        billing_id = bill.pk
        bill.delete()
        deleted = capture_existing(billing_id)
        post.return_value = (
            200,
            {
                "service_id": 10,
                "customer_id": 20,
                "snapshot_at": deleted.payload["snapshot_at"],
            },
        )
        self.assertEqual(deliver(deleted), 20)
        deleted.refresh_from_db()
        self.assertEqual(deleted.customer_id, 20)
        self.assertEqual(deleted.acknowledged_at, deleted.snapshot_at)

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.tasks.send_hosted_snapshot.delay")
    def test_independent_capture_retries(self, send: Mock) -> None:
        ids = [
            Billing.objects.create(state=Billing.STATE_ACTIVE, plan=self.plan_b).pk
            for _ in range(3)
        ]
        with patch(
            "wlhosted.integrations.tasks.capture_hosted_snapshot.delay"
        ) as enqueue:
            sync_hosted_billing(ids)
            self.assertEqual(enqueue.call_args_list, [call(pk) for pk in ids])
        with patch(
            "wlhosted.integrations.tasks.capture",
            side_effect=[True, RetrySnapshot(), True, RetrySnapshot()],
        ) as capture_mock:
            capture_hosted_snapshot(ids[0])
            with self.assertRaises(RetrySnapshot):
                capture_hosted_snapshot(ids[1])
            capture_hosted_snapshot(ids[2])
            with self.assertRaises(RetrySnapshot):
                capture_hosted_snapshot(ids[1])
        self.assertEqual(
            capture_mock.call_args_list, [call(pk) for pk in [*ids, ids[1]]]
        )
        self.assertEqual(send.call_args_list, [call(ids[0]), call(ids[2])])

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    def test_deleted_inventory_evidence(self) -> None:
        bill = self.create_trial()
        billing_id = bill.pk
        payment = str(uuid.uuid4())
        bill.payment = {"all": [payment]}
        bill.save()
        bill.delete()
        row = next(
            row for row in collect_inventory()["billings"] if row["id"] == billing_id
        )
        self.assertTrue(row["deleted"])
        self.assertTrue(row["paid_history"])
        self.assertEqual(row["references"], {payment: ["deletion_snapshot"]})
        self.assertEqual(row["state"], "terminated")
        self.assertEqual(row["payment_mode"], "local")

    @override_settings(OFFER_HOSTING=True, PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.tasks.lookup_billings")
    @patch("wlhosted.integrations.tasks.capture_hosted_snapshot.delay")
    def test_active_libre_registration(self, enqueue: Mock, lookup: Mock) -> None:
        bill = Billing.objects.create(state=Billing.STATE_ACTIVE, plan=self.plan_d)
        add_billing_owner(bill, self.user)
        self.assertTrue(collect_inventory()["billings"][0]["active_libre"])
        lookup.return_value = {str(bill.pk): "none"}
        sync_hosted_billing(bill.pk)
        lookup.assert_called_once_with([bill.pk])
        enqueue.assert_not_called()
        self.assertFalse(BillingSyncState.objects.filter(pk=bill.pk).exists())

        lookup.return_value = {str(bill.pk): "outstanding"}
        sync_hosted_billing(bill.pk)
        enqueue.assert_not_called()
        for evidence in ("history", "linked"):
            lookup.return_value = {str(bill.pk): evidence}
            sync_hosted_billing(bill.pk)
            enqueue.assert_called_once_with(bill.pk)
            enqueue.reset_mock()

        snapshot = capture_existing(bill.pk)
        self.assertEqual(snapshot.payload["registration"], "checkout")
        snapshot.payload["registration"] = "create"
        snapshot.save(update_fields=["payload"])
        with patch(
            "wlhosted.integrations.tasks.sync_hosted_billing.delay"
        ) as reclassify:
            send_hosted_snapshot(bill.pk)
            reclassify.assert_called_once_with(bill.pk)

        customer = Customer.objects.create(user_id=-1, origin=get_origin())
        with patch("wlhosted.integrations.snapshots.post_snapshot") as post:

            def acknowledge(
                payload: dict[str, object],
            ) -> tuple[int, dict[str, object]]:
                self.assertEqual(payload["registration"], "create")
                return 200, {
                    "service_id": 1,
                    "customer_id": customer.pk,
                    "snapshot_at": payload["snapshot_at"],
                }

            post.side_effect = acknowledge
            self.create_payment(billing=bill.pk)
            post.assert_called_once()
        self.assertEqual(Payment.objects.get().customer_id, customer.pk)
        lookup.reset_mock()
        sync_hosted_billing(bill.pk)
        lookup.assert_not_called()
        enqueue.assert_called_once_with(bill.pk)

        bill.payment = {"all": [str(uuid.uuid4())]}
        self.assertEqual(billing_registration(bill), "existing")
        bill.payment_mode = Billing.PaymentMode.EXTERNAL
        with self.assertNumQueries(0), self.assertNumQueries(0, using="payments_db"):
            self.assertEqual(billing_registration(bill), "create")

    def test_trial_financial_evidence(self) -> None:
        billing = self.create_trial()
        self.assertEqual(billing_registration(billing), "checkout")
        billing.state = Billing.STATE_TERMINATED
        self.assertEqual(billing_registration(billing), "checkout")
        billing.payment = {"all": ["invalid"]}
        self.assertEqual(billing_registration(billing), "existing")
        billing.payment = {}
        billing.billinglog_set.create(event=BillingEvent.PAYMENT)
        self.assertEqual(billing_registration(billing), "existing")
        bad_id = billing.billinglog_set.create(
            event=BillingEvent.PAYMENT, details={"payment_id": "bad"}
        )
        bad_summary = billing.billinglog_set.create(
            event=BillingEvent.PAYMENT, summary="Billing paid via invalid"
        )
        valid = str(uuid.uuid4())
        billing.billinglog_set.create(
            event=BillingEvent.PAYMENT, details={"payment_id": valid}
        )
        evidence = billing_evidence(billing)
        self.assertTrue(evidence["paid_history"])
        self.assertEqual(evidence["received"], [valid])
        self.assertCountEqual(
            evidence["invalid_sources"],
            [f"event:{bad_id.pk}", f"event:{bad_summary.pk}"],
        )
        billing.payment_mode = Billing.PaymentMode.EXTERNAL
        self.assertEqual(billing_registration(billing), "create")
        billing.payment_mode = Billing.PaymentMode.LOCAL
        billing.state = Billing.STATE_ACTIVE
        self.assertEqual(billing_registration(billing), "existing")
        billing.billinglog_set.all().delete()
        self.assertEqual(billing_registration(billing), "create")

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.tasks.capture_hosted_snapshot.delay")
    def test_active_paid_billing_skips_deferral_queries(self, enqueue: Mock) -> None:
        bill = Billing.objects.create(
            state=Billing.STATE_ACTIVE,
            plan=self.plan_b,
            payment={"all": [str(uuid.uuid4())]},
        )
        # Only the existing associations and unlinked billing with its plan.
        with self.assertNumQueries(2), self.assertNumQueries(0, using="payments_db"):
            sync_hosted_billing(bill.pk)
        enqueue.assert_called_once_with(bill.pk)
        self.assertEqual(billing_registration(bill), "existing")

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.tasks.lookup_billings")
    @patch("wlhosted.integrations.tasks.capture_hosted_snapshot.delay")
    def test_failed_attempt_evidence(self, enqueue: Mock, lookup: Mock) -> None:
        bill = self.create_trial()
        customer = Customer.objects.create(user_id=-1, origin=get_origin())
        keys = [
            str(Payment.objects.create(customer=customer, amount=10, state=state).pk)
            for state in (Payment.REJECTED, Payment.CANCELLED)
        ]
        bill.payment = {"all": keys}
        bill.save()
        self.assertEqual(billing_registration(bill), "checkout")
        self.assertEqual(
            collect_inventory()["billings"][0]["references"],
            {key: ["billing.all"] for key in keys},
        )
        lookup.return_value = {str(bill.pk): "none"}
        sync_hosted_billing([bill.pk])
        lookup.assert_called_once_with([bill.pk])
        enqueue.assert_not_called()
        bill.payment["recurring"] = keys[0]
        self.assertEqual(billing_registration(bill), "existing")
        bill.state = Billing.STATE_TERMINATED
        self.assertEqual(billing_registration(bill), "checkout")

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.snapshots.post_snapshot")
    def test_delete_failed_attempt_only(self, post: Mock) -> None:
        customer = Customer.objects.create(user_id=-1, origin=get_origin())
        attempt = Payment.objects.create(
            customer=customer, amount=10, state=Payment.REJECTED
        )
        bill = Billing.objects.create(
            state=Billing.STATE_TERMINATED,
            plan=self.plan_b,
            payment={"all": [str(attempt.pk)]},
        )
        pk = bill.pk
        bill.delete()
        deleted = capture_existing(pk)
        post.return_value = (
            200,
            {"deleted": True, "snapshot_at": deleted.payload["snapshot_at"]},
        )
        self.assertIsNone(deliver(deleted))
        self.assertEqual(post.call_args.args[0]["registration"], "if_present")

    @patch("wlhosted.integrations.snapshots.post_snapshot")
    def test_merged_customer_acknowledgement(self, post: Mock) -> None:
        bill = self.create_trial()
        BillingSyncState.objects.create(pk=bill.pk, customer_id=12)
        snapshot = capture_existing(bill.pk)
        post.return_value = (
            200,
            {
                "snapshot_at": snapshot.payload["snapshot_at"],
                "service_id": 42,
                "customer_id": 34,
            },
        )
        self.assertEqual(deliver(snapshot), 34)
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.customer_id, 34)
        self.assertEqual(snapshot.acknowledged_at, snapshot.snapshot_at)

    @override_settings(
        PAYMENT_SNAPSHOT_ENABLED=True, PAYMENT_SECRET=TEST_PAYMENT_SECRET
    )
    @patch("wlhosted.integrations.snapshots.fetch_url")
    def test_snapshot_history_revocation_and_ordering(self, fetch: Mock) -> None:
        bill = self.create_trial()
        first, second = str(uuid.uuid4()), str(uuid.uuid4())
        bill.payment = {"all": [first], "recurring": first}
        bill.save()
        Invoice.objects.create(
            billing=bill,
            start=timezone.now(),
            end=timezone.now(),
            amount=10,
            payment={"pk": second},
        )
        old = capture_existing(bill.pk)
        self.assertEqual(old.payload["payment_ids"], sorted([first, second]))
        self.assertEqual(old.payload["administrators"], [str(self.user.pk)])
        self.assertEqual(old.payload["workspace_id"], str(bill.workspace_id))
        self.assertEqual(old.payload["usage"]["projects"], 1)
        self.assertEqual(old.payload["plan"], self.plan_b.slug)
        self.assertTrue(old.payload["paid"])
        self.user.team_memberships.filter(
            group__defining_workspace=bill.workspace
        ).delete()
        with patch(
            "wlhosted.integrations.snapshots.timezone.now", return_value=old.snapshot_at
        ):
            new = capture_existing(bill.pk)
        self.assertGreater(captured_at(new), captured_at(old))
        self.assertEqual(new.payload["administrators"], [])

        def ack(snapshot: BillingSyncState, customer: int) -> httpx2.Response:
            return httpx2.Response(
                200,
                json={
                    "service_id": 1,
                    "customer_id": customer,
                    "snapshot_at": snapshot.payload["snapshot_at"],
                },
            )

        fetch.return_value = ack(new, 2)
        self.assertEqual(deliver(new), 2)
        fetch.return_value = ack(old, 1)
        self.assertEqual(deliver(old), 2)
        current = capture_existing(bill.pk)
        fetch.side_effect = [
            httpx2.Response(
                409,
                json={
                    "error": "payment_customer_conflict",
                    "billing": bill.pk,
                    "customer_id": 2,
                },
            ),
            ack(current, 2),
        ]
        self.assertEqual(deliver(current), 2)
        payloads = [
            loads(
                call.kwargs["data"]["payload"],
                key=TEST_PAYMENT_SECRET,
                salt="weblate.hosted",
            )
            for call in fetch.call_args_list[-2:]
        ]
        self.assertEqual(
            payloads, [current.payload, {**current.payload, "payment_ids": []}]
        )
        billing_id = bill.pk
        bill.invoice_set.all().delete()
        bill.delete()
        deleted = capture_existing(billing_id)
        self.assertTrue(deleted.deleted)
        self.assertGreater(captured_at(deleted), captured_at(current))
        self.assertEqual(deleted.payload["state"], "terminated")
        self.assertEqual(deleted.payload["administrators"], [])

    @override_settings(
        PAYMENT_SNAPSHOT_ENABLED=True, PAYMENT_SECRET=TEST_PAYMENT_SECRET
    )
    @patch("wlhosted.integrations.snapshots.fetch_url")
    def test_first_registration_errors(self, fetch: Mock) -> None:
        state = capture_existing(self.create_trial().pk)
        for error, exception in (
            ("payment_unavailable", RetrySnapshot),
            ("multiple_payers", SnapshotError),
            ("payment_billing_conflict", SnapshotError),
            ("service_conflict", SnapshotError),
        ):
            with self.subTest(error=error):
                state.association_conflict = False
                state.save(update_fields=["association_conflict"])
                fetch.return_value = httpx2.Response(
                    409, json={"error": error, "billing": state.pk}
                )
                with self.assertRaises(exception):
                    deliver(state)
                state.refresh_from_db()
                self.assertEqual(
                    state.association_conflict, error != "payment_unavailable"
                )
                self.assertIsNone(state.customer_id)
        self.assertEqual(fetch.call_count, 4)

    @override_settings(
        PAYMENT_SNAPSHOT_ENABLED=True, PAYMENT_SECRET=TEST_PAYMENT_SECRET
    )
    @patch("wlhosted.integrations.snapshots.fetch_url")
    def test_authoritative_checkout(self, fetch: Mock) -> None:
        url = reverse("create-billing")
        params = {"plan": self.plan_a.pk, "period": "m"}
        fetch.return_value = httpx2.Response(503)
        self.client.post(url, params)
        bill = Billing.objects.get()
        self.assertEqual(bill.state, Billing.STATE_TERMINATED)
        self.assertEqual(
            BillingSyncState.objects.get(pk=bill.pk).payload["workspace_name"],
            str(bill.workspace_id),
        )
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(Customer.objects.exists())
        customer = Customer.objects.create(origin=get_origin(), user_id=-1)

        registration_modes: list[str] = []

        def acknowledge(
            method: str, url: str, *, data: dict[str, str], **kwargs: object
        ) -> httpx2.Response:
            payload = loads(
                data["payload"], key=TEST_PAYMENT_SECRET, salt="weblate.hosted"
            )
            registration_modes.append(payload["registration"])
            return httpx2.Response(
                200,
                json={
                    "customer_id": customer.pk,
                    "service_id": 1,
                    "snapshot_at": payload["snapshot_at"],
                },
            )

        fetch.side_effect = acknowledge
        self.create_payment(billing=bill.pk)
        payment = Payment.objects.get()
        self.assertEqual(payment.extra["billing"], bill.pk)
        self.assertEqual(payment.customer_id, customer.pk)
        self.assertEqual(
            BillingSyncState.objects.get(pk=bill.pk).customer_id, customer.pk
        )
        self.create_payment(billing=bill.pk)
        self.assertEqual(registration_modes, ["create"])
        self.assertEqual(fetch.call_count, 2)
        payment.state = Payment.ACCEPTED
        payment.save()
        # Access to another workspace using the same payer grants no access here.
        other_billing = Billing.objects.create(plan=self.plan_a)
        add_billing_owner(other_billing, self.user)
        BillingSyncState.objects.create(pk=other_billing.pk, customer_id=customer.pk)
        self.user.team_memberships.filter(
            group__defining_workspace=bill.workspace
        ).delete()
        self.assertRedirects(self.client.get(url, {"payment": str(payment.pk)}), url)
        payment.refresh_from_db()
        self.assertEqual(payment.state, Payment.ACCEPTED)
        self.client.post(url, {**params, "billing": bill.pk})
        self.assertEqual(Payment.objects.count(), 2)
        pending_payments()
        bill.refresh_from_db()
        self.assertEqual(bill.state, Billing.STATE_ACTIVE)
        self.assertEqual(bill.payment["recurring"], str(payment.pk))
        self.assertEqual(
            bill.billinglog_set.get(event=BillingEvent.PAYMENT).user, self.user
        )
        add_billing_owner(bill, self.user)
        Customer.objects.filter(pk=customer.pk).update(origin="https://example.net/")
        self.client.post(url, {**params, "billing": bill.pk})
        self.assertEqual(registration_modes, ["create", "existing"])
        self.assertEqual(Payment.objects.count(), 2)

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.tasks.sync_hosted_billing.delay")
    def test_reconciliation_and_rollback(self, enqueue: Mock) -> None:
        bill = self.create_trial()
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            bill.save()
            transaction.set_rollback(True)
        enqueue.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.user.team_memberships.filter(
                group__defining_workspace=bill.workspace
            ).delete()
        enqueue.assert_called_with(bill.pk)
        enqueue.side_effect = OSError("Broker unavailable")
        with (
            self.assertLogs("django", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            bill.save()
        enqueue.side_effect = None
        old = capture_existing(bill.pk)
        pk = bill.pk
        with override_settings(PAYMENT_SNAPSHOT_ENABLED=False):
            bill.delete()
        enqueue.reset_mock()
        reconcile_hosted_billings()
        enqueue.assert_called_once_with(pk)
        deleted = capture_existing(pk)
        self.assertTrue(deleted.deleted)
        self.assertGreater(captured_at(deleted), captured_at(old))
        self.assertEqual(deleted.payload["administrators"], [])
        self.assertEqual(capture_existing(pk).snapshot_at, deleted.snapshot_at)
        deleted.acknowledged_at = deleted.snapshot_at
        deleted.save(update_fields=["acknowledged_at"])
        enqueue.reset_mock()
        reconcile_hosted_billings()
        enqueue.assert_not_called()

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    def test_crm_invoice_and_mismatched_customer(self) -> None:
        bill = self.create_trial()
        customer = Customer.objects.create(origin=get_origin(), user_id=-1)
        other = Customer.objects.create(origin=get_origin(), user_id=self.user.pk)
        BillingSyncState.objects.create(pk=bill.pk, customer_id=customer.pk)
        extra = {
            "billing": bill.pk,
            "hosted_renewal": True,
            "service": 123,
            "period": "y",
        }
        for payer in (other, customer):
            Payment.objects.create(
                customer=payer,
                amount=121,
                amount_fixed=True,
                description="CRM renewal",
                extra=extra,
                state=Payment.ACCEPTED,
            )
        pending_payments()
        self.assertEqual(bill.invoice_set.count(), 1)
        self.assertEqual(bill.invoice_set.get().amount, 121)
        self.assertEqual(Payment.objects.get(customer=other).state, Payment.ACCEPTED)
        self.assertEqual(
            Payment.objects.get(customer=customer).state, Payment.PROCESSED
        )
        self.assertIsNone(bill.billinglog_set.get(event=BillingEvent.PAYMENT).user)

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.snapshots.post_snapshot")
    def test_trial_outstanding_payment(self, post: Mock) -> None:
        bill = self.create_trial()
        post.return_value = 409, {"billing": bill.pk, "error": "outstanding_payment"}
        for period in ("m", "y"):
            with self.subTest(period=period):
                response = self.client.post(
                    reverse("create-billing"),
                    {"billing": bill.pk, "plan": self.plan_a.pk, "period": period},
                    follow=True,
                )
                self.assertContains(
                    response, f"An earlier payment for billing {bill.pk}"
                )
                self.assertEqual(response.context["billing"], bill)
                self.assertEqual(response.context["selected_plan"], self.plan_a)
                self.assertNotContains(response, "Create new billing plan")
        self.assertEqual(Billing.objects.get(), bill)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(Customer.objects.exists())

    def test_legacy_payment_cutover(self) -> None:
        self.create_payment()
        payment = Payment.objects.get()
        payment.state = Payment.ACCEPTED
        payment.save()
        with override_settings(PAYMENT_SNAPSHOT_ENABLED=True):
            pending_payments()
            self.assertFalse(Billing.objects.exists())
            with override_settings(PAYMENT_LEGACY_PAYMENT_IDS=[str(payment.pk)]):
                pending_payments()
        self.assertEqual(Payment.objects.get().state, Payment.PROCESSED)
        self.assertEqual(Billing.objects.count(), 1)

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    def test_refresh_invalid_customer(self) -> None:
        bill = self.create_trial()
        correct = Customer.objects.create(origin=get_origin(), user_id=-1)
        wrong = Customer.objects.create(origin="https://example.net", user_id=-1)
        state = capture_existing(bill.pk)
        for cached_id in (correct.pk + wrong.pk + 1, wrong.pk):
            state.customer_id = cached_id
            state.save(update_fields=["customer_id"])
            with patch(
                "wlhosted.integrations.forms.deliver", return_value=correct.pk
            ) as refresh:
                self.assertEqual(billing_customer(bill.pk), correct)
            refresh.assert_called_once()

    @patch.object(BillingForm, "initiate_payment", side_effect=ValueError("test"))
    def test_legacy_checkout_rollback(self, _initiate: Mock) -> None:
        with self.assertRaises(ValueError):
            self.create_payment()
        self.assertFalse(Customer.objects.exists())

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    @patch("wlhosted.integrations.tasks.sync_hosted_billing.delay")
    def test_administrator_eligibility(self, enqueue: Mock) -> None:
        bill = self.create_trial()
        with self.captureOnCommitCallbacks(execute=True):
            self.user.save(update_fields=["last_login"])
            self.user.save()
        enqueue.assert_not_called()
        for field in ("is_active", "is_bot"):
            with self.captureOnCommitCallbacks(execute=True):
                setattr(self.user, field, not getattr(self.user, field))
                self.user.save(update_fields=[field] if field == "is_active" else None)
            enqueue.assert_called_once_with(bill.pk)
            enqueue.reset_mock()

    @override_settings(
        PAYMENT_SNAPSHOT_ENABLED=True, PAYMENT_SECRET=TEST_PAYMENT_SECRET
    )
    @patch("wlhosted.integrations.snapshots.fetch_url")
    def test_timeout_response(self, fetch: Mock) -> None:
        fetch.return_value = httpx2.Response(408)
        with self.assertRaises(RetrySnapshot):
            deliver(capture_existing(self.create_trial().pk))

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    def test_unattributed_rejections(self) -> None:
        bill = self.create_trial()
        customer = Customer.objects.create(origin=get_origin(), user_id=-1)
        for missing, deleted, association, level, reason in (
            (True, False, None, "INFO", "billing deleted or missing"),
            (False, True, customer.pk, "INFO", "billing deleted or missing"),
            (False, False, None, "WARNING", "customer association missing"),
            (False, False, customer.pk + 1, "ERROR", "customer mismatch"),
        ):
            with self.subTest(reason=reason, deleted=deleted):
                BillingSyncState.objects.update_or_create(
                    pk=bill.pk,
                    defaults={"customer_id": association, "deleted": deleted},
                )
                payment = Payment.objects.create(
                    customer=customer,
                    state=Payment.REJECTED,
                    extra={"billing": bill.pk + 200 if missing else bill.pk},
                    amount=1,
                )
                with self.assertLogs(
                    "wlhosted.integrations.models", level=level
                ) as logged:
                    pending_payments()
                    pending_payments()
                fingerprint = hashlib.sha256(payment.pk.bytes).hexdigest()[:16]
                self.assertEqual(
                    logged.output,
                    [
                        f"{level}:wlhosted.integrations.models:Rejected Hosted payment {fingerprint}: {reason}"
                    ],
                )
                payment.refresh_from_db()
                self.assertTrue(payment.extra["billing_rejection_logged"])
                self.assertFalse(
                    bill.billinglog_set.filter(
                        event=BillingEvent.PAYMENT_REJECTED
                    ).exists()
                )

    @override_settings(PAYMENT_SNAPSHOT_ENABLED=True)
    def test_checkout_matches_snapshot_owners(self) -> None:
        bill = self.create_trial()
        membership = self.user.team_memberships.get(
            group__defining_workspace=bill.workspace
        )
        role = Role.objects.create(name="Checkout permission test")
        membership.group.roles.set([role])

        def check(expected: bool) -> None:
            self.assertEqual(
                checkout_billings(self.user).filter(pk=bill.pk).exists(), expected
            )
            self.assertEqual(self.user in get_billing_owners(bill), expected)

        role.permissions.set(Permission.objects.filter(codename="workspace.edit"))
        check(False)
        with patch.object(User, "has_perm", return_value=True):
            check(False)
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        check(False)
        role.permissions.set(
            Permission.objects.filter(codename="workspace.edit_members")
        )
        check(True)
        self.user.is_superuser = False
        self.user.save(update_fields=["is_superuser"])
        check(True)
        membership.limit_languages.add(Language.objects.get(code="en"))
        check(False)
        membership.limit_languages.clear()
        check(True)
        for field in ("is_active", "is_bot"):
            setattr(self.user, field, not getattr(self.user, field))
            self.user.save(update_fields=[field])
            check(False)
            setattr(self.user, field, not getattr(self.user, field))
            self.user.save(update_fields=[field])
            check(True)

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    @patch("wlhosted.integrations.tasks.notify_user_change.delay")
    def test_partial_profile_save(self, notify: Mock) -> None:
        profile = get_user_sync_profile(self.user)
        self.user.username = "unsaved"
        self.user.email = "persisted@example.org"
        self.user.is_active = False
        with self.captureOnCommitCallbacks(execute=True):
            self.user.save(update_fields=["last_login"])
        notify.assert_not_called()
        with self.captureOnCommitCallbacks(execute=True):
            self.user.save(update_fields=["email"])
        notify.assert_called_once()
        payload = notify.call_args.args[0]
        self.assertEqual(payload["changes"], {"email": self.user.email})
        self.assertEqual(payload["profile"], {**profile, "email": self.user.email})

    @override_settings(
        PAYMENT_SNAPSHOT_ENABLED=True, PAYMENT_SECRET=TEST_PAYMENT_SECRET
    )
    @patch("wlhosted.integrations.tasks.sync_hosted_billing.delay")
    @patch("wlhosted.integrations.tasks.reconcile_hosted_billings.delay")
    def test_sync_command(self, full: Mock, single: Mock) -> None:
        for overrides in ({"PAYMENT_SECRET": ""}, {"PAYMENT_SNAPSHOT_ENABLED": False}):
            with override_settings(**overrides), self.assertRaises(CommandError):
                call_command("sync_hosted_billings")
        full.assert_not_called()
        call_command("sync_hosted_billings", "1", "2")
        self.assertEqual(single.call_args_list, [call(1), call(2)])
        call_command("sync_hosted_billings")
        full.assert_called_once_with()

    def test_create(self) -> None:
        response = self.client.get(reverse("create-billing"))
        self.assertContains(response, "Plan A")
        self.assertContains(response, "Plan B")
        self.assertNotContains(response, "Plan C")
        self.assertNotContains(response, "Plan D")
        self.create_payment(period="y")
        self.assertEqual(Payment.objects.count(), 1)
        self.assertEqual(Customer.objects.count(), 1)
        payment = Payment.objects.all()[0]
        self.assertEqual(payment.amount, self.plan_a.yearly_price)
        self.assertEqual(payment.extra, {"plan": self.plan_a.pk, "period": "y"})
        customer = payment.customer
        self.assertEqual(customer.invoice_email_format, "both")
        customer.invoice_email_format = "xml"
        customer.save(update_fields=["invoice_email_format"])
        self.create_payment(period="m")
        self.assertEqual(Payment.objects.count(), 2)
        self.assertEqual(Customer.objects.count(), 1)
        payment = Payment.objects.exclude(uuid=payment.uuid)[0]
        self.assertEqual(payment.amount, self.plan_a.price)
        self.assertEqual(payment.customer.invoice_email_format, "xml")

    @override_settings(PAYMENT_DEBUG=True)
    def test_repeat_decimal_amount(self) -> None:
        self.create_payment()
        payment = Payment.objects.get()
        payment.backend = "pay"
        payment.save(update_fields=["backend"])

        repeated = payment.repeat_payment(skip_previous=True, amount=Decimal("12.34"))

        self.assertIsInstance(repeated, Payment)
        if not isinstance(repeated, Payment):
            self.fail("Recurring payment was not created")
        repeated.refresh_from_db()
        self.assertEqual(repeated.amount, Decimal("12.34"))

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    @patch("wlhosted.payments.models.fetch_url")
    def test_trigger_payment_remotely(self, fetch_url) -> None:
        self.create_payment()
        payment = Payment.objects.get()
        fetch_url.return_value = httpx2.Response(
            302,
            request=httpx2.Request("POST", payment.get_payment_url()),
            headers={"location": reverse("create-billing")},
        )

        payment.trigger_remotely()

        fetch_url.assert_called_once_with(
            "POST",
            payment.get_payment_url(),
            follow_redirects=False,
            raise_for_status=False,
            data={"method": payment.backend, "secret": TEST_PAYMENT_SECRET},
            timeout=60,
        )

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    @patch("wlhosted.payments.models.fetch_url")
    def test_trigger_payment_remotely_error(self, fetch_url) -> None:
        self.create_payment()
        payment = Payment.objects.get()
        fetch_url.return_value = httpx2.Response(
            500, request=httpx2.Request("POST", payment.get_payment_url())
        )

        with self.assertRaises(httpx2.HTTPStatusError):
            payment.trigger_remotely()

    def test_user_sync_payload(self) -> None:
        self.assertEqual(
            get_user_sync_payload(self.user),
            {
                "provider": "https://hosted.weblate.org/idp/metadata",
                "external_id": str(self.user.pk),
                "profile": {
                    "username": "testuser",
                    "last_name": "Weblate Test",
                    "email": "weblate@example.org",
                    "active": True,
                    "is_active": True,
                },
                "changes": {
                    "username": "testuser",
                    "last_name": "Weblate Test",
                    "email": "weblate@example.org",
                    "active": True,
                    "is_active": True,
                },
            },
        )
        self.assertEqual(
            get_user_sync_payload(self.user, {"is_active": False})["changes"],
            {"is_active": False, "active": False},
        )

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    def test_queue_user_sync_refreshes_cursor(self) -> None:
        sync_state = UserSyncState.objects.get_or_create(user=self.user)[0]
        old_updated = timezone.now() - relativedelta(hours=1)
        UserSyncState.objects.filter(pk=sync_state.pk).update(updated=old_updated)

        with (
            patch("wlhosted.integrations.tasks.notify_user_change.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            queue_user_sync(self.user)

        sync_state.refresh_from_db()
        self.assertGreater(sync_state.updated, old_updated)
        delay.assert_called_once()

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    def test_queue_user_sync_notifies_after_commit(self) -> None:
        with (
            patch("wlhosted.integrations.tasks.notify_user_change.delay") as delay,
            self.captureOnCommitCallbacks(execute=False) as callbacks,
        ):
            queue_user_sync(self.user)
            delay.assert_not_called()

        self.assertEqual(len(callbacks), 1)
        delay.assert_not_called()

    @override_settings(PAYMENT_SECRET="")
    def test_queue_user_sync_no_payment_secret(self) -> None:
        UserSyncState.objects.filter(user=self.user).delete()

        with patch("wlhosted.integrations.tasks.notify_user_change.delay") as delay:
            queue_user_sync(self.user)

        self.assertFalse(UserSyncState.objects.filter(user=self.user).exists())
        delay.assert_not_called()

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    @patch("wlhosted.integrations.tasks.fetch_url")
    def test_notify_user_change(self, fetch_url) -> None:
        notify_user_change(get_user_sync_payload(self.user))

        fetch_url.assert_called_once()
        self.assertEqual(
            fetch_url.call_args.args,
            ("POST", "https://weblate.org/api/user/"),
        )
        self.assertEqual(fetch_url.call_args.kwargs["timeout"], 60)
        payload = loads(
            fetch_url.call_args.kwargs["data"]["payload"],
            key=TEST_PAYMENT_SECRET,
            salt="weblate.user",
        )
        self.assertEqual(payload["external_id"], str(self.user.pk))
        self.assertEqual(payload["profile"]["email"], "weblate@example.org")

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    def test_api_users(self) -> None:
        UserSyncState.objects.get_or_create(user=self.user)
        response = self.client.post(
            reverse("hosted-api-users"),
            {
                "payload": dumps(
                    {"since": ""},
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_SYNC_SALT,
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response.headers["Cache-Control"])
        payload = loads(
            response.json()["payload"],
            key=TEST_PAYMENT_SECRET,
            salt=USER_SYNC_RESPONSE_SALT,
        )
        self.assertIn(
            str(self.user.pk), {user["external_id"] for user in payload["users"]}
        )

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    def test_api_users_requires_post(self) -> None:
        response = self.client.get(
            reverse("hosted-api-users"),
            {
                "payload": dumps(
                    {"since": ""},
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_SYNC_SALT,
                )
            },
        )

        self.assertEqual(response.status_code, 405)

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    def test_api_users_incremental(self) -> None:
        stale_user = self.user
        with patch("wlhosted.integrations.tasks.notify_user_change.delay"):
            changed_user = User.objects.create_user(
                username="changed",
                email="changed@example.org",
                password=TESTPASSWORD,
            )
        since = timezone.now() - relativedelta(minutes=30)
        changed_updated = timezone.now() - relativedelta(minutes=10)
        UserSyncState.objects.get_or_create(user=stale_user)
        UserSyncState.objects.filter(user=stale_user).update(
            updated=timezone.now() - relativedelta(hours=1)
        )
        UserSyncState.objects.get_or_create(user=changed_user)
        UserSyncState.objects.filter(user=changed_user).update(updated=changed_updated)

        response = self.client.post(
            reverse("hosted-api-users"),
            {
                "payload": dumps(
                    {"since": since.isoformat()},
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_SYNC_SALT,
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        payload = loads(
            response.json()["payload"],
            key=TEST_PAYMENT_SECRET,
            salt=USER_SYNC_RESPONSE_SALT,
        )
        self.assertEqual(
            [user["external_id"] for user in payload["users"]],
            [str(changed_user.pk)],
        )
        self.assertEqual(payload["cursor"], changed_updated.isoformat())

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    def test_api_users_invalid_cursor(self) -> None:
        for since in ("invalid", 1, True, "2026-05-25T12:00:00"):
            with self.subTest(since=since):
                response = self.client.post(
                    reverse("hosted-api-users"),
                    {
                        "payload": dumps(
                            {"since": since},
                            key=TEST_PAYMENT_SECRET,
                            salt=USER_SYNC_SALT,
                        )
                    },
                )

                self.assertEqual(response.status_code, 400)

    @override_settings(PAYMENT_SECRET="")
    def test_api_users_no_payment_secret(self) -> None:
        response = self.client.post(
            reverse("hosted-api-users"),
            {"payload": dumps({"since": ""}, key="", salt=USER_SYNC_SALT)},
        )

        self.assertEqual(response.status_code, 400)

    @override_settings(
        ENABLE_HTTPS=True,
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
        SITE_DOMAIN="hosted.example.org",
    )
    def test_api_user_ensure_creates_user(self) -> None:
        mail.outbox.clear()
        with (
            patch("wlhosted.integrations.tasks.notify_user_change.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                reverse("hosted-api-user-ensure"),
                {
                    "payload": dumps(
                        {
                            "email": "created@example.org",
                            "full_name": "Created User",
                        },
                        key=TEST_PAYMENT_SECRET,
                        salt=USER_ENSURE_SALT,
                    )
                },
            )

        self.assertEqual(response.status_code, 200)
        user = User.objects.get(email="created@example.org")
        self.assertEqual(user.username, "created")
        self.assertEqual(user.full_name, "Created User")
        self.assertFalse(user.has_usable_password())
        payload = loads(
            response.json()["payload"],
            key=TEST_PAYMENT_SECRET,
            salt=USER_ENSURE_RESPONSE_SALT,
        )
        self.assertTrue(payload["created"])
        self.assertEqual(payload["user"]["external_id"], str(user.pk))

        audit = AuditLog.objects.get(user=user, activity="external-create")
        self.assertIn("created externally from weblate.org", audit.get_message())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(
            "Weblate.org has created this Hosted Weblate sign-in account",
            mail.outbox[0].body,
        )
        self.assertIn("purchased Weblate services", mail.outbox[0].body)
        self.assertIn("Set account password", " ".join(mail.outbox[0].body.split()))
        self.assertIn("verification_code=", mail.outbox[0].body)
        self.assertIn(
            f"https://hosted.example.org{reverse('social:complete', args=('email',))}",
            mail.outbox[0].body,
        )

    @override_settings(
        ENABLE_HTTPS=True,
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
        SITE_DOMAIN="hosted.example.org",
    )
    def test_api_user_ensure_uses_concurrently_created_user(self) -> None:
        def create_concurrent_user(email: str) -> str:
            User.objects.create_user(
                username="created",
                email=email,
                password=TESTPASSWORD,
                full_name="Created Elsewhere",
            )
            return "created-1"

        mail.outbox.clear()
        with (
            patch("wlhosted.integrations.tasks.notify_user_change.delay"),
            patch(
                "wlhosted.integrations.views.make_unique_username",
                side_effect=create_concurrent_user,
            ),
        ):
            response = self.client.post(
                reverse("hosted-api-user-ensure"),
                {
                    "payload": dumps(
                        {
                            "email": "created@example.org",
                            "full_name": "Created User",
                        },
                        key=TEST_PAYMENT_SECRET,
                        salt=USER_ENSURE_SALT,
                    )
                },
            )

        self.assertEqual(response.status_code, 200)
        user = User.objects.get(email="created@example.org")
        payload = loads(
            response.json()["payload"],
            key=TEST_PAYMENT_SECRET,
            salt=USER_ENSURE_RESPONSE_SALT,
        )
        self.assertFalse(payload["created"])
        self.assertEqual(payload["user"]["external_id"], str(user.pk))
        self.assertEqual(user.full_name, "Created Elsewhere")
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(
        PAYMENT_SECRET=TEST_PAYMENT_SECRET,
        SITE_DOMAIN="hosted.example.org",
    )
    def test_api_user_ensure_uses_existing_user(self) -> None:
        with patch("wlhosted.integrations.tasks.notify_user_change.delay"):
            existing = User.objects.create_user(
                username="existing",
                email="existing@example.org",
                password=TESTPASSWORD,
                full_name="Existing User",
            )
        mail.outbox.clear()

        response = self.client.post(
            reverse("hosted-api-user-ensure"),
            {
                "payload": dumps(
                    {
                        "email": "existing@example.org",
                        "full_name": "Changed User",
                    },
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_SALT,
                )
            },
        )

        self.assertEqual(response.status_code, 200)
        existing.refresh_from_db()
        self.assertEqual(existing.full_name, "Existing User")
        payload = loads(
            response.json()["payload"],
            key=TEST_PAYMENT_SECRET,
            salt=USER_ENSURE_RESPONSE_SALT,
        )
        self.assertFalse(payload["created"])
        self.assertEqual(payload["user"]["external_id"], str(existing.pk))
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(
            AuditLog.objects.filter(user=existing, activity="external-create").exists()
        )

    def test_make_unique_username_canonicalizes_email_case(self) -> None:
        self.assertEqual(make_unique_username("Created@Example.ORG"), "created")

    @override_settings(PAYMENT_SECRET=TEST_PAYMENT_SECRET)
    def test_api_user_ensure_rejects_invalid_payload(self) -> None:
        response = self.client.post(
            reverse("hosted-api-user-ensure"),
            {
                "payload": dumps(
                    {"email": "not-an-email", "full_name": "Invalid"},
                    key=TEST_PAYMENT_SECRET,
                    salt=USER_ENSURE_SALT,
                )
            },
        )

        self.assertEqual(response.status_code, 400)

    @override_settings(PAYMENT_SECRET="")
    def test_api_user_ensure_no_payment_secret(self) -> None:
        response = self.client.post(reverse("hosted-api-user-ensure"))

        self.assertEqual(response.status_code, 400)

    def test_pending_payments(self) -> None:
        self.test_create()
        Payment.objects.all().update(state=Payment.ACCEPTED)
        pending_payments()
        self.assertFalse(Payment.objects.filter(state=Payment.ACCEPTED).exists())

    def test_rejected_existing_payment_log(self) -> None:
        bill = self.create_trial()
        self.create_payment(billing=bill.pk)
        payment = Payment.objects.get()
        payment.state = Payment.REJECTED
        payment.details = {
            "reject_reason": "Card declined\nby gateway",
            "gateway_secret": "not logged",
        }
        payment.save(update_fields=["state", "details"])

        pending_payments()
        pending_payments()

        log = bill.billinglog_set.get(event=BillingEvent.PAYMENT_REJECTED)
        self.assertEqual(log.user, self.user)
        self.assertEqual(log.details["payment_id"], str(payment.pk))
        self.assertEqual(log.details["period"], "y")
        self.assertEqual(log.details["outcome"], "rejected")
        self.assertEqual(log.details["reason"], "Card declined by gateway")
        self.assertNotIn("gateway_secret", log.details)
        payment.refresh_from_db()
        self.assertTrue(payment.extra["billing_rejection_logged"])
        self.assertEqual(
            bill.billinglog_set.filter(event=BillingEvent.PAYMENT_REJECTED).count(),
            1,
        )

    def test_rejected_deleted_plan_uses_initiated_payment_log(self) -> None:
        bill = self.create_trial()
        self.create_payment(billing=bill.pk)
        payment = Payment.objects.get()
        payment.state = Payment.REJECTED
        payment.save(update_fields=["state"])
        plan_id = self.plan_a.pk
        self.plan_a.delete()

        pending_payments()
        pending_payments()

        log = bill.billinglog_set.get(event=BillingEvent.PAYMENT_REJECTED)
        self.assertEqual(log.details["plan"], {"id": plan_id, "name": "Plan A"})
        payment.refresh_from_db()
        self.assertTrue(payment.extra["billing_rejection_logged"])
        bill.refresh_from_db()
        self.assertEqual(bill.plan, self.plan_b)

    def test_rejected_deleted_plan_does_not_block_accepted_payment(self) -> None:
        bill = self.create_trial()
        self.create_payment(billing=bill.pk)
        rejected = Payment.objects.get()
        rejected.state = Payment.REJECTED
        rejected.details = {"reject_reason": "Card declined"}
        rejected.save(update_fields=["state", "details"])
        bill.billinglog_set.filter(event=BillingEvent.PAYMENT_INITIATED).delete()
        plan_id = self.plan_a.pk
        self.plan_a.delete()
        self.create_payment(billing=bill.pk, plan=self.plan_b.pk)
        accepted = Payment.objects.exclude(pk=rejected.pk).get()
        accepted.state = Payment.ACCEPTED
        accepted.save(update_fields=["state"])

        pending_payments()

        log = bill.billinglog_set.get(event=BillingEvent.PAYMENT_REJECTED)
        self.assertEqual(log.details["plan"], {"id": plan_id, "name": f"#{plan_id}"})
        self.assertIn("Card declined", str(log.get_details_display()))
        accepted.refresh_from_db()
        self.assertEqual(accepted.state, Payment.PROCESSED)

    def test_accepted_deleted_plan_requires_existing_plan(self) -> None:
        bill = self.create_trial()
        self.create_payment(billing=bill.pk)
        Payment.objects.update(state=Payment.ACCEPTED)
        self.plan_a.delete()

        with self.assertRaises(Plan.DoesNotExist):
            pending_payments()

    def test_rejected_new_payment_does_not_create_billing_log(self) -> None:
        self.create_payment()
        Payment.objects.update(state=Payment.REJECTED)

        pending_payments()

        self.assertFalse(Billing.objects.exists())
        payment = Payment.objects.get()
        self.assertTrue(payment.extra["billing_rejection_logged"])

    def test_existing_billing(self) -> None:
        bill = self.create_trial()
        bill.removal = timezone.now()
        bill.save(update_fields=["removal"])
        bill_args = {"billing": bill.pk}
        # Test default selection
        response = self.client.get(reverse("create-billing"))
        self.assertContains(response, "Trial")
        # Test manual selection
        response = self.client.get(reverse("create-billing"), bill_args)
        self.assertContains(response, "Trial")
        # Test invalid selection
        response = self.client.get(reverse("create-billing"), {"billing": "x"})
        self.assertNotContains(response, "Trial")
        # Create payment for billing
        self.create_payment(**bill_args)
        payment = Payment.objects.all()[0]
        bill_args["plan"] = self.plan_a.pk
        bill_args["period"] = "y"
        # The billing should be stored in the payment
        self.assertEqual(payment.extra, bill_args)
        initiated = bill.billinglog_set.get(event=BillingEvent.PAYMENT_INITIATED)
        self.assertEqual(initiated.user, self.user)
        self.assertEqual(initiated.details["payment_id"], str(payment.pk))
        self.assertEqual(initiated.details["plan"]["id"], self.plan_a.pk)
        self.assertEqual(initiated.details["period"], "y")
        self.assertFalse(initiated.details["automatic"])

        # Accept the payment
        Payment.objects.all().update(state=Payment.ACCEPTED)
        pending_payments()
        # User should get notification that project scheduled for removal is now paid
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "[Weblate] Your billing plan was paid")

    @override_settings(
        PAYMENT_CHECKOUT_PAUSED=True,
        PAYMENT_ENABLED=True,
        PAYMENT_SNAPSHOT_ENABLED=True,
    )
    def test_checkout_pause(self) -> None:
        billing = self.create_trial()
        count = Billing.objects.count()
        url = reverse("create-billing")
        with patch("wlhosted.integrations.forms.billing_customer") as resolve:
            for params in (
                {"plan": self.plan_a.pk, "period": "m"},
                {"plan": self.plan_b.pk, "period": "y", "billing": billing.pk},
            ):
                for response in (
                    self.client.post(url, params, follow=True),
                    self.client.get(url, {**params, "do": "1"}, follow=True),
                ):
                    self.assertContains(
                        response, "New Hosted payments are temporarily paused."
                    )
            resolve.assert_not_called()
        self.assertEqual(Billing.objects.count(), count)
        self.assertFalse(Payment.objects.exists())
        self.assertFalse(Customer.objects.exists())

    @override_settings(PAYMENT_CHECKOUT_PAUSED=True, PAYMENT_ENABLED=True)
    def test_cutover_keeps_expiry_email_actions(self) -> None:
        billing = self.create_trial()
        for plan, action in (
            (self.plan_b, "New payment"),
            (self.plan_d, "Request approval for Libre hosting"),
        ):
            Billing.objects.filter(pk=billing.pk).update(
                plan=plan, expiry=timezone.now(), state=Billing.STATE_TRIAL
            )
            notify_expired()
            message = mail.outbox[-1]
            if not isinstance(message, mail.EmailMultiAlternatives):
                self.fail("Expected a billing notification with an HTML alternative")
            self.assertIn(action, str(message.alternatives[0][0]))

    def test_cutover_inventory_reconciliation(self) -> None:
        customer = Customer.objects.create(origin=get_origin(), user_id=-1)
        for state in (Payment.PENDING, Payment.ACCEPTED):
            Payment.objects.create(customer=customer, amount=10, state=state)
        flagged = Payment.objects.create(
            customer=customer,
            amount=10,
            state=Payment.ACCEPTED,
            extra={"billing": 42, "hosted_reconciliation_required": True},
        )
        output = StringIO()
        call_command("hosted_cutover", "inventory", "--format=json", stdout=output)
        rows = json.loads(output.getvalue())["outstanding"]
        self.assertEqual(len(rows), 3)
        for row in rows:
            self.assertIs(
                row["reconciliation_required"], row["payment"] == str(flagged.pk)
            )
        output = StringIO()
        call_command("hosted_cutover", "inventory", stdout=output)
        self.assertIn("reconciliation required: True", output.getvalue())
        self.assertIn("reconciliation required: False", output.getvalue())

    def test_cutover_inventory_and_recovery(self) -> None:
        bill = self.create_trial()
        self.create_payment()
        payment = Payment.objects.get()
        output = StringIO()
        call_command("hosted_cutover", "inventory", "--format=json", stdout=output)
        data = json.loads(output.getvalue())
        self.assertEqual(data["version"], 3)
        self.assertEqual(data["billings"][0]["state"], "trial")
        self.assertEqual(data["billings"][0]["payment_mode"], "local")
        self.assertEqual(data["outstanding"][0]["payment"], str(payment.pk))
        self.assertIsNone(data["outstanding"][0]["billing"])
        self.assertTrue(data["outstanding"][0]["legacy_candidate"])
        self.assertIs(data["outstanding"][0]["reconciliation_required"], False)
        text = StringIO()
        call_command("hosted_cutover", "inventory", stdout=text)
        self.assertIn(
            f"customer {payment.customer_id}, legacy candidate: True", text.getvalue()
        )
        bill.billinglog_set.create(
            event=BillingEvent.PAYMENT, summary=f"Billing paid via {payment.pk}"
        )
        with TemporaryDirectory() as directory:
            reviewed = Path(directory) / "reviewed.json"
            with self.assertRaisesMessage(CommandError, f"Cannot read {reviewed}"):
                call_command("hosted_cutover", "recover", "--reviewed", str(reviewed))
            reviewed.write_text(
                json.dumps(
                    [
                        {
                            "billing": bill.pk,
                            "payment": str(payment.pk),
                            "customer": payment.customer_id,
                        }
                    ]
                )
            )
            args = ["hosted_cutover", "recover", "--reviewed", str(reviewed)]
            with self.assertRaises(CommandError):
                call_command(*args, "--apply")
            payment.state = Payment.PROCESSED
            payment.save(update_fields=["state"])
            call_command(*args, stdout=output)
            bill.refresh_from_db()
            self.assertNotIn(str(payment.pk), bill.payment.get("all", []))
            pairs = [(bill.pk, payment.pk, payment.customer_id)] * 2
            for apply in (False, True):
                result = recover(pairs, apply=apply)
                self.assertIn("already recorded", result[1])
            call_command(*args, "--apply", stdout=output)
            call_command(*args, "--apply", stdout=output)
            bill.refresh_from_db()
            self.assertEqual(bill.payment["all"], [str(payment.pk)])
            payment.extra["billing"] = bill.pk + 1
            payment.save(update_fields=["extra"])
            with self.assertRaises(CommandError):
                call_command(*args, "--apply")

    def test_recovery_with_failed_attempt(self) -> None:
        bill = self.create_trial()
        customer = Customer.objects.create(user_id=-1, origin=get_origin())
        rejected = Payment.objects.create(
            customer=customer, amount=10, state=Payment.REJECTED
        )
        paid = Payment.objects.create(
            customer=customer, amount=10, state=Payment.PROCESSED
        )
        bill.billinglog_set.create(
            event=BillingEvent.PAYMENT, details={"payment_id": str(paid.pk)}
        )
        bill.payment = {"all": [str(rejected.pk)], "recurring": str(rejected.pk)}
        bill.save()
        reviewed = [(bill.pk, paid.pk, customer.pk)]
        with self.assertRaises(CommandError):
            recover(reviewed, apply=True)
        del bill.payment["recurring"]
        bill.save()
        recover(reviewed, apply=True)
        bill.refresh_from_db()
        self.assertEqual(bill.payment["all"], [str(rejected.pk), str(paid.pk)])

    def test_cutover_malformed_history(self) -> None:
        bill = self.create_trial()
        malformed: tuple[object, ...] = (None, False, [], "")
        for value in malformed:
            with self.subTest(value=value):
                bill.payment = value
                self.assertIn(
                    "billing.payment", billing_evidence(bill)["invalid_sources"]
                )

    def test_error_handling(self) -> None:
        response = self.client.post(reverse("create-billing"))
        self.assertContains(response, "This field is required")

        with override_settings(PAYMENT_ENABLED=False):
            response = self.client.post(
                reverse("create-billing"), {"plan": self.plan_a.id, "period": "y"}
            )
            self.assertRedirects(response, reverse("create-billing"))

    @override_settings(PAYMENT_REDIRECT_URL="http://example.com/payment")
    def test_payment_redirects(self) -> None:
        # Invalid UUID
        self.assertRedirects(
            self.client.get(reverse("create-billing"), {"payment": "i"}),
            reverse("create-billing"),
        )
        self.create_payment()
        self.enterContext(override_settings(PAYMENT_CHECKOUT_PAUSED=True))
        payment = Payment.objects.all()[0]
        bill_url = reverse("billing")
        create_url = reverse("create-billing")
        pay_url = "http://example.com/payment"
        pay_params = {"payment": str(payment.uuid)}
        # New should redirect to payment interface
        self.assertRedirects(
            self.client.get(create_url, pay_params),
            pay_url,
            fetch_redirect_response=False,
        )
        # Pending should redirect to billings
        payment.state = Payment.PENDING
        payment.save()
        self.assertRedirects(self.client.get(create_url, pay_params), bill_url)
        # Accepted should redirect to billings
        payment.state = Payment.ACCEPTED
        payment.save()
        response = self.client.get(create_url, pay_params, follow=True)
        bill_url = Billing.objects.get().get_absolute_url()
        self.assertRedirects(response, bill_url)
        # Processed should redirect to billings
        payment.state = Payment.PROCESSED
        payment.save()
        self.assertRedirects(
            self.client.get(create_url, pay_params, follow=True),
            bill_url,
        )
        # Rejected should redirect to create
        payment.state = Payment.REJECTED
        payment.save()
        self.assertRedirects(self.client.get(create_url, pay_params), create_url)
        # Non existing should redirect to create
        payment.delete()
        self.assertRedirects(self.client.get(create_url, pay_params), create_url)

    def do_complete(
        self, customer_name: str = "", *, expect_billing_list: bool = False, **kwargs
    ):
        self.create_payment(**kwargs)
        payment = Payment.objects.all()[0]
        if customer_name:
            Customer.objects.update(name=customer_name)
        payment.state = Payment.ACCEPTED
        payment.save()
        response = self.client.get(
            reverse("create-billing"), {"payment": str(payment.uuid)}, follow=True
        )
        if "billing" in kwargs:
            billing = Billing.objects.get(pk=kwargs["billing"])
        else:
            billing = Billing.objects.all()[0]
        expected_url = (
            reverse("billing") if expect_billing_list else billing.get_absolute_url()
        )
        self.assertRedirects(response, expected_url)
        return billing

    def test_complete(self) -> None:
        bill = self.do_complete()
        self.assertEqual(bill.state, Billing.STATE_ACTIVE)
        self.assertEqual(bill.plan, self.plan_a)
        created = bill.billinglog_set.get(event=BillingEvent.CREATED)
        payment = bill.billinglog_set.get(event=BillingEvent.PAYMENT)
        self.assertEqual(created.user, self.user)
        self.assertEqual(payment.user, self.user)
        self.assertEqual(payment.details["plan"]["id"], self.plan_a.pk)
        self.assertEqual(payment.details["period"], "y")
        self.assertEqual(payment.details["outcome"], "received")
        self.assertFalse(payment.details["automatic"])

    def test_complete_decimal_vat_amount(self) -> None:
        self.create_payment()
        payment = Payment.objects.get()
        payment.amount = Decimal("0.50")
        payment.state = Payment.ACCEPTED
        payment.save(update_fields=["amount", "state"])
        payment.customer.country = "CZ"
        payment.customer.save(update_fields=["country"])

        pending_payments()

        invoice = Invoice.objects.get()
        self.assertEqual(payment.vat_amount, Decimal("0.61"))
        self.assertAlmostEqual(invoice.amount, 0.61)

    def test_complete_customer_name(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        self.assertEqual(bill.customer_name, "Acme Billing LLC")

    def test_customer_name_signal(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        customer = Customer.objects.get()

        customer.name = "Updated Customer"
        with self.captureOnCommitCallbacks(using="payments_db", execute=True):
            customer.save(update_fields=["name"])

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Updated Customer")

    def test_customer_name_signal_ignores_blank_name(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        customer = Customer.objects.get()

        customer.name = ""
        with self.captureOnCommitCallbacks(using="payments_db", execute=True):
            customer.save(update_fields=["name"])

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Acme Billing LLC")

    def test_sync_customer_names(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        Customer.objects.update(name="Updated outside this process")

        sync_customer_names()

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Updated outside this process")

    def test_sync_customer_names_ignores_blank_name(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        Customer.objects.update(name="")

        sync_customer_names()

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Acme Billing LLC")

    def test_customer_name_signal_updates_multiple_billings(self) -> None:
        self.do_complete(customer_name="Acme Billing LLC")
        self.do_complete(customer_name="Acme Billing LLC", expect_billing_list=True)
        customer = Customer.objects.get()

        customer.name = "Updated Customer"
        with self.captureOnCommitCallbacks(using="payments_db", execute=True):
            customer.save(update_fields=["name"])

        self.assertEqual(Billing.objects.count(), 2)
        self.assertFalse(
            Billing.objects.exclude(customer_name="Updated Customer").exists()
        )

    def test_customer_name_signal_uses_latest_payment_customer(self) -> None:
        bill = self.do_complete(customer_name="Original Customer")
        original_customer = Customer.objects.get()
        current_customer = Customer.objects.create(
            name="Current Customer",
            origin="https://example.com",
            user_id=self.user.pk + 1,
        )
        current_payment = Payment.objects.create(
            amount=10,
            customer=current_customer,
            description="Payment from current customer",
        )
        last_invoice = bill.invoice_set.order_by("-end")[0]
        Invoice.objects.create(
            billing=bill,
            start=last_invoice.end + relativedelta(days=1),
            end=last_invoice.end + relativedelta(months=1),
            amount=10,
            payment={"pk": str(current_payment.pk)},
        )
        bill.customer_name = current_customer.name
        bill.save(update_fields=["customer_name"])

        original_customer.name = "Changed Original Customer"
        with self.captureOnCommitCallbacks(using="payments_db", execute=True):
            original_customer.save(update_fields=["name"])

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Current Customer")

        current_customer.name = "Changed Current Customer"
        with self.captureOnCommitCallbacks(using="payments_db", execute=True):
            current_customer.save(update_fields=["name"])

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Changed Current Customer")

    def test_sync_customer_names_ignores_malformed_latest_payment(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        last_invoice = bill.invoice_set.order_by("-end")[0]
        bill.payment = {}
        bill.save(update_fields=["payment"])
        Invoice.objects.create(
            billing=bill,
            start=last_invoice.end + relativedelta(days=1),
            end=last_invoice.end + relativedelta(months=1),
            amount=10,
            payment={"pk": "not-a-payment-uuid"},
        )
        Customer.objects.update(name="Updated outside this process")

        sync_customer_names()

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Updated outside this process")

    def test_customer_name_signal_ignores_other_changes(self) -> None:
        self.do_complete(customer_name="Acme Billing LLC")
        customer = Customer.objects.get()
        customer.email = "updated@example.com"

        with (
            patch("wlhosted.integrations.models.sync_billing_customer_names") as sync,
            self.captureOnCommitCallbacks(using="payments_db", execute=True),
        ):
            customer.save()

        sync.assert_not_called()

    def test_customer_name_signal_waits_for_commit(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        customer = Customer.objects.get()
        customer.name = "Updated Customer"

        with self.captureOnCommitCallbacks(using="payments_db") as callbacks:
            customer.save(update_fields=["name"])

        self.assertEqual(len(callbacks), 1)
        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Acme Billing LLC")

    def test_customer_name_signal_ignores_rollback(self) -> None:
        bill = self.do_complete(customer_name="Acme Billing LLC")
        customer = Customer.objects.get()
        customer.name = "Rolled back Customer"

        with transaction.atomic(using="payments_db"):
            customer.save(update_fields=["name"])
            transaction.set_rollback(True, using="payments_db")

        customer.refresh_from_db()
        self.assertEqual(customer.name, "Acme Billing LLC")
        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Acme Billing LLC")

    def test_payment_lookup_is_batched(self) -> None:
        customer = Customer.objects.create(
            name="Acme Billing LLC",
            origin="https://example.com",
            user_id=self.user.pk,
        )
        payment = Payment.objects.create(
            amount=10,
            customer=customer,
            description="Payment",
        )

        with (
            patch("wlhosted.integrations.models.PAYMENT_QUERY_BATCH_SIZE", 2),
            CaptureQueriesContext(connections["payments_db"]) as queries,
        ):
            result = get_billing_payment((uuid.uuid4(), uuid.uuid4(), payment.pk), None)

        self.assertEqual(result, payment)
        self.assertEqual(len(queries), 2)

    def test_sync_customer_names_revalidates_latest_payment(self) -> None:
        bill = self.do_complete(customer_name="Original Customer")
        Customer.objects.update(name="Changed Original Customer")
        current_customer = Customer.objects.create(
            name="Current Customer",
            origin="https://example.com",
            user_id=self.user.pk + 1,
        )
        current_payment = Payment.objects.create(
            amount=10,
            customer=current_customer,
            description="Payment from current customer",
        )
        last_invoice = bill.invoice_set.order_by("-end")[0]

        def process_concurrent_payment(billing_id, customer) -> None:
            Invoice.objects.create(
                billing_id=billing_id,
                start=last_invoice.end + relativedelta(days=1),
                end=last_invoice.end + relativedelta(months=1),
                amount=10,
                payment={"pk": str(current_payment.pk)},
            )
            Billing.objects.filter(pk=billing_id).update(
                customer_name=current_customer.name
            )
            sync_billing_customer_name(billing_id, customer)

        with patch(
            "wlhosted.integrations.models.sync_billing_customer_name",
            side_effect=process_concurrent_payment,
        ):
            sync_customer_names()

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Current Customer")

    def test_complete_monthly(self) -> None:
        self.do_complete(period="m")
        bill = Billing.objects.all()[0]
        self.assertEqual(bill.state, Billing.STATE_ACTIVE)
        self.assertEqual(bill.plan, self.plan_a)

    def test_complete_trial(self) -> None:
        bill = self.create_trial()
        bill = self.do_complete(billing=bill.pk)
        self.assertEqual(bill.state, Billing.STATE_ACTIVE)
        self.assertEqual(bill.plan, self.plan_a)

    def test_complete_trial_logs_plan_change_details(self) -> None:
        bill = self.create_trial()
        old_plan = bill.plan
        bill = self.do_complete(billing=bill.pk)

        log = bill.billinglog_set.get(event=BillingEvent.PAYMENT)
        self.assertEqual(log.user, self.user)
        self.assertEqual(
            log.details,
            {
                "payment_id": log.summary.removeprefix("Billing paid via "),
                "plan": {"id": self.plan_a.pk, "name": self.plan_a.name},
                "period": "y",
                "automatic": False,
                "outcome": "received",
                "old_plan": {"id": old_plan.pk, "name": old_plan.name},
                "new_plan": {"id": self.plan_a.pk, "name": self.plan_a.name},
            },
        )
        display = str(log.get_details_display())
        self.assertIn("Payment", display)
        self.assertIn(f'Changed from "{old_plan}" to "{self.plan_a}".', display)

    def test_complete_trial_same_plan_logs_payment_details(self) -> None:
        bill = Billing.objects.create(state=Billing.STATE_TRIAL, plan=self.plan_a)
        add_billing_owner(bill, self.user)
        bill = self.do_complete(billing=bill.pk)

        log = bill.billinglog_set.get(event=BillingEvent.PAYMENT)
        self.assertEqual(log.details["plan"]["id"], self.plan_a.pk)
        self.assertNotIn("old_plan", log.details)
        self.assertNotIn("new_plan", log.details)
        self.assertIn("Payment", log.get_details_display())

    def test_complete_updates_customer_name(self) -> None:
        bill = self.create_trial()
        bill = self.do_complete(billing=bill.pk, customer_name="Updated Customer")
        self.assertEqual(bill.customer_name, "Updated Customer")

    def test_complete_second(self) -> None:
        bill = self.create_trial()
        now = timezone.now()
        Invoice.objects.create(
            billing=bill, start=now, end=now + relativedelta(months=1), amount=10
        )
        old_i = bill.invoice_set.all()[0]
        bill = self.do_complete(billing=bill.pk)
        self.assertEqual(bill.state, Billing.STATE_ACTIVE)
        self.assertEqual(bill.plan, self.plan_a)
        self.assertEqual(bill.invoice_set.count(), 2)
        new_i = bill.invoice_set.exclude(pk=old_i.pk)[0]
        self.assertLess(old_i.end, new_i.start)

    def prepare_recurring(self, method):
        self.create_payment(period="y")
        payment = Payment.objects.all()[0]

        # Complete the payment
        backend = get_backend(method)(payment)
        backend.initiate(None, "", "")
        Customer.objects.update(
            name="Michal Čihař",
            address="Zdiměřická 1439",
            city="149 00 Praha 4",
            country="CZ",
            vat="CZ8003280318",
        )
        backend.complete(None)

        response = self.client.get(
            reverse("create-billing"), {"payment": str(payment.uuid)}, follow=True
        )
        billing = Billing.objects.all()[0]
        self.assertRedirects(response, billing.get_absolute_url())

        # Check recurrence is stored
        bill = Billing.objects.all()[0]
        invoices = bill.invoice_set.count()

        # Fake end of last invoice
        last_invoice = bill.invoice_set.order_by("-start")[0]
        last_invoice.end = timezone.now() - relativedelta(days=7)
        last_invoice.save()

        payment.refresh_from_db()
        return payment, bill, invoices

    def run_recurring(self, *, add_project: bool = True, add_user: bool = True) -> None:
        # Make sure billing has a project
        bill = Billing.objects.get()
        project = Project.objects.create(name="Project", slug="project")
        if add_project:
            bill.add_project(project)
        if add_user:
            project.add_user(self.user)
        # Invoke recurring payment
        with patch("wlhosted.payments.models.fetch_url"):
            recurring_payments()

    @override_settings(
        PAYMENT_DEBUG=True, PAYMENT_REDIRECT_URL="http://example.com/payment"
    )
    def test_recurring(self) -> None:
        """Test recurring payments."""
        payment, bill, invoices = self.prepare_recurring("pay")
        self.assertEqual(bill.payment["recurring"], str(payment.pk))
        self.assertEqual(bill.customer_name, "Michal Čihař")

        self.enterContext(override_settings(PAYMENT_CHECKOUT_PAUSED=True))
        self.run_recurring()

        # Complete the payment (we've faked the payment server above)
        recurring_payment = Payment.objects.exclude(pk=payment.pk)[0]
        backend = get_backend("pay")(recurring_payment)
        backend.initiate(None, "", "")
        backend.complete(None)

        # Process pending payments
        pending_payments()

        # There should be additional invoice on the billing
        self.assertEqual(invoices + 1, bill.invoice_set.count())
        recurring_log = bill.billinglog_set.get(
            event=BillingEvent.PAYMENT,
            details__payment_id=str(recurring_payment.pk),
        )
        self.assertIsNone(recurring_log.user)
        self.assertTrue(recurring_log.details["automatic"])
        bill.refresh_from_db()
        self.assertEqual(bill.payment["recurring"], str(payment.pk))

    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring_accepted_after_termination(self) -> None:
        original, bill, invoices = self.prepare_recurring("pay")
        repeated = original.repeat_payment(billing=bill.pk, plan=None)
        bill.state = Billing.STATE_TERMINATED
        bill.payment.pop("recurring")
        bill.save()
        repeated.state = Payment.ACCEPTED
        repeated.save()

        with self.assertLogs("wlhosted.integrations.models", level="WARNING"):
            pending_payments()

        bill.refresh_from_db()
        repeated.refresh_from_db()
        self.assertEqual(repeated.state, Payment.PROCESSED)
        self.assertEqual(bill.state, Billing.STATE_TERMINATED)
        self.assertNotIn("recurring", bill.payment)
        self.assertIn(str(repeated.pk), bill.payment["all"])
        self.assertEqual(bill.invoice_set.count(), invoices + 1)
        self.assertTrue(
            bill.billinglog_set.get(
                event=BillingEvent.PAYMENT, details__payment_id=str(repeated.pk)
            ).details["review_required"]
        )

    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring_accepted_after_cancellation(self) -> None:
        original, bill, _invoices = self.prepare_recurring("pay")
        repeated = original.repeat_payment(billing=bill.pk, plan=None)
        bill.payment.pop("recurring")
        bill.save(update_fields=["payment"])
        repeated.state = Payment.ACCEPTED
        repeated.save()
        pending_payments()
        bill.refresh_from_db()
        self.assertNotIn("recurring", bill.payment)
        self.assertEqual(bill.state, Billing.STATE_ACTIVE)

    @override_settings(
        PAYMENT_DEBUG=True, PAYMENT_REDIRECT_URL="http://example.com/payment"
    )
    def test_plan_priced_recurrence_from_fixed_invoice(self) -> None:
        original, billing, _invoices = self.prepare_recurring("pay")
        original.amount = Decimal(121)
        original.amount_fixed = True
        project = Project.objects.create(name="Project", slug="project")
        billing.add_project(project)
        project.add_user(self.user)
        billing.plan.price = 100
        billing.plan.yearly_price = 1000
        billing.plan.save(update_fields=["price", "yearly_price"])

        for period in ("m", "y"):
            for country in ("CZ", "US"):
                with self.subTest(period=period, country=country):
                    Customer.objects.filter(pk=original.customer_id).update(
                        country=country, vat=""
                    )
                    original.extra = {**original.extra, "period": period}
                    original.save(update_fields=["amount", "amount_fixed", "extra"])
                    with patch("wlhosted.payments.models.fetch_url"):
                        recurring_payments()
                    repeated = Payment.objects.get(repeat=original)
                    expected = Decimal(100 if period == "m" else 1000)
                    self.assertFalse(repeated.amount_fixed)
                    self.assertEqual(repeated.amount, expected)
                    self.assertEqual(
                        repeated.vat_amount,
                        expected * Decimal("1.21") if country == "CZ" else expected,
                    )
                    original.refresh_from_db()
                    self.assertTrue(original.amount_fixed)
                    self.assertEqual(original.vat_amount, Decimal(121))
                    repeated.delete()

    @override_settings(
        PAYMENT_DEBUG=True, PAYMENT_REDIRECT_URL="http://example.com/payment"
    )
    def test_recurring_updates_customer_name(self) -> None:
        """Test recurring payments update customer name."""
        payment, bill, _invoices = self.prepare_recurring("pay")
        Customer.objects.update(name="Updated Recurring Customer")

        self.run_recurring()

        recurring_payment = Payment.objects.exclude(pk=payment.pk)[0]
        backend = get_backend("pay")(recurring_payment)
        backend.initiate(None, "", "")
        backend.complete(None)
        pending_payments()

        bill.refresh_from_db()
        self.assertEqual(bill.customer_name, "Updated Recurring Customer")

    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring_none(self) -> None:
        """Test method without support for recurring payments."""
        # The pending method does not support recurring payments
        payment, bill, _invoices = self.prepare_recurring("pending")
        self.assertNotIn("recurring", bill.payment)

        self.run_recurring()

        # There should be no new payment
        self.assertFalse(Payment.objects.exclude(pk=payment.pk).exists())

    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring_invalid(self) -> None:
        """Test handling of invalid (removed) method."""
        payment, bill, _invoices = self.prepare_recurring("pay")
        self.assertEqual(bill.payment["recurring"], str(payment.pk))

        # Fake payment method
        payment.backend = "invalid"
        payment.save(update_fields=["backend"])

        self.run_recurring()

        # There should be no new payment
        self.assertFalse(Payment.objects.exclude(pk=payment.pk).exists())
        # Recurrence should be disabled
        bill = Billing.objects.get(pk=bill.pk)
        self.assertNotIn("recurring", bill.payment)

    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring_no_project(self) -> None:
        """Test handling recurring payment when there is no project."""
        payment, bill, _invoices = self.prepare_recurring("pay")
        self.assertEqual(bill.payment["recurring"], str(payment.pk))

        self.run_recurring(add_project=False)

        # There should be no new payment
        self.assertFalse(Payment.objects.exclude(pk=payment.pk).exists())

    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring_no_users(self) -> None:
        """Test handling of recurring payment when there are no users."""
        payment, bill, _invoices = self.prepare_recurring("pay")
        self.assertEqual(bill.payment["recurring"], str(payment.pk))

        self.run_recurring(add_user=False)

        # There should be no new payment
        self.assertFalse(Payment.objects.exclude(pk=payment.pk).exists())

    @override_settings(
        PAYMENT_DEBUG=True, PAYMENT_REDIRECT_URL="http://example.com/payment"
    )
    def test_recurring_one_error(self) -> None:
        """Test handling of single failed recurring payments."""
        payment, bill, invoices = self.prepare_recurring("pay")
        self.assertEqual(bill.payment["recurring"], str(payment.pk))

        Payment.objects.create(
            repeat=payment, customer=payment.customer, state=Payment.REJECTED, amount=1
        )

        self.run_recurring()

        # Complete the payment (we've faked the payment server above)
        recure_payment = Payment.objects.exclude(pk=payment.pk).exclude(amount=1)[0]
        backend = get_backend("pay")(recure_payment)
        backend.initiate(None, "", "")
        backend.complete(None)

        # Process pending payments
        pending_payments()

        # There should be additional invoice on the billing
        self.assertEqual(invoices + 1, bill.invoice_set.count())

    @override_settings(PAYMENT_DEBUG=True)
    def test_recurring_more_error(self) -> None:
        """Test handling of more failed recurring payments."""
        payment, bill, _invoices = self.prepare_recurring("pay")
        self.assertEqual(bill.payment["recurring"], str(payment.pk))

        Payment.objects.create(
            repeat=payment, customer=payment.customer, state=Payment.PROCESSED, amount=1
        )
        # Ensure rest is after processed one
        sleep(1)
        Payment.objects.create(
            repeat=payment, customer=payment.customer, state=Payment.REJECTED, amount=1
        )
        Payment.objects.create(
            repeat=payment, customer=payment.customer, state=Payment.REJECTED, amount=1
        )
        Payment.objects.create(
            repeat=payment, customer=payment.customer, state=Payment.REJECTED, amount=1
        )

        self.run_recurring()

        # There should be no new payment
        self.assertFalse(
            Payment.objects.exclude(pk=payment.pk).exclude(amount=1).exists()
        )
        # Recurrence should be disabled
        bill = Billing.objects.get(pk=bill.pk)
        self.assertNotIn("recurring", bill.payment)


class ConcurrentSnapshotTest(TransactionTestCase):
    databases = "__all__"

    def test_simultaneous_first_captures(self) -> None:
        plan = Plan.objects.create(name="Concurrent", slug="concurrent")
        billing = Billing.objects.create(plan=plan)
        barrier = Barrier(2)

        def worker() -> datetime:
            try:
                barrier.wait(timeout=10)
                return captured_at(capture_existing(billing.pk))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(worker) for _ in range(2)]
            timestamps = [future.result(timeout=30) for future in futures]

        self.assertNotEqual(*timestamps)
        state = BillingSyncState.objects.get(pk=billing.pk)
        self.assertEqual(state.snapshot_at, max(timestamps))
