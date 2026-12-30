# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise the installed Hosted policy, commands and workers."""

import json
import os
from datetime import timedelta
from pathlib import Path

import pytest
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.core.management import CommandError
from django.utils import timezone
from weblate.billing import models
from weblate.billing.models import BILLING_POLICY_VERSION, Billing, Invoice, Plan
from weblate.trans.models import Component, Project
from weblate.trans.tests.utils import create_test_user
from worker import command

from wlhosted.integrations.authority import allows_local
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    CheckoutReservation,
    HostedConf,
    add_billing_owner,
)
from wlhosted.integrations.ownership import Owner, ownership
from wlhosted.integrations.snapshots import (
    RetrySnapshot,
    SnapshotError,
    capture,
    deliver,
    post_snapshot,
)
from wlhosted.integrations.tasks import pending_payments, recurring_payments
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Customer, Payment


def connect(url):
    expected = Path(os.environ["PYTHONPATH"].split(os.pathsep)[1])
    assert Path(models.__file__).is_relative_to(expected)
    assert BILLING_POLICY_VERSION == 1
    settings.PAYMENT_WEBSITE_URL = url
    settings.PAYMENT_REDIRECT_URL = url + "/{language}/payment/{uuid}/"


def seed(period="m", days=2):
    consent = period not in {"cancelled", "once"}
    recurring = "" if period == "once" else period
    if not consent:
        period = "m"
        if recurring:
            recurring = "m"
    owner = create_test_user()
    Plan.objects.create(
        name="160k", slug="160k", price=150, yearly_price=1500, public=True
    )
    plan = Plan.objects.create(
        name="40k", slug="40k", price=70, yearly_price=700, public=True
    )
    bill = Billing.objects.create(
        plan=plan,
        state=Billing.STATE_ACTIVE,
        expiry=timezone.now() + timedelta(days=days),
    )
    add_billing_owner(bill, owner)
    project = Project.objects.create(name="Project", slug="project")
    bill.add_project(project)
    project.add_user(owner, "Administration")
    if period == "trial":
        bill.state = Billing.STATE_TRIAL
        bill.save()
        return bill.pk, []
    customer = Customer.objects.create(
        origin=get_origin(),
        user_id=owner.pk,
        name="Synthetic",
        country="US",
        email="owner@example.com",
        address="1 Test",
        city="Test",
        postcode="12345",
    )
    end = timezone.localdate() + timedelta(days=days)
    amount = 70 if period == "m" else 700
    delta = relativedelta(months=1 if period == "m" else 12)
    start = end - delta - delta
    keys = []
    parent = None
    for finish in (end - delta, end):
        payment = Payment.objects.create(
            customer=customer,
            amount=amount,
            state=Payment.PROCESSED,
            backend="thepay2-card",
            extra={"billing": bill.pk, "plan": plan.pk, "period": period},
            recurring=recurring,
            repeat=parent if recurring else None,
        )
        parent = payment
        Payment.objects.filter(pk=payment.pk).update(
            created=timezone.now() - timedelta(days=(end - start).days)
        )
        keys.append(str(payment.pk))
        Invoice.objects.create(
            billing=bill,
            start=start,
            end=finish - timedelta(days=1),
            amount=amount,
            currency=Invoice.CURRENCY_EUR,
            payment={"pk": keys[-1]},
        )
        start = finish
    bill.payment = {"all": keys}
    if consent:
        bill.payment["recurring"] = keys[0]
    bill.save()
    return bill.pk, keys


def checkout(action, billing, service=0, apply=True):
    return json.loads(
        command(
            "hosted_checkout",
            action,
            billing=billing,
            service=service,
            reason="Step 08",
            apply=apply,
            format="json",
        )
    )["status"]


def enable_checkout():
    settings.PAYMENT_SNAPSHOT_ENABLED = True
    settings.PAYMENT_ENTITLEMENT_ENABLED = True
    settings.PAYMENT_WEBSITE_CHECKOUT_ENABLED = True


def register(billing):
    enable_checkout()
    assert checkout("register", billing, apply=False) == "would_register"
    assert checkout("register", billing) == "registered"
    return BillingSyncState.objects.get(pk=billing).service_id


def sync(billing, activity=False):
    settings.PAYMENT_RECURRING_ACTIVITY_ENABLED = activity
    command("sync_hosted_billings", str(billing))
    state = BillingSyncState.objects.get(pk=billing)
    assert state.acknowledged_at == state.snapshot_at
    Path(settings.MEDIA_ROOT).parent.joinpath("inventory.json").write_text(
        command("hosted_cutover", "subscriptions")
    )
    return state.payload.get("recurring_activity")


def inspect_state(billing):
    pending_payments()
    recurring_payments()
    bill = Billing.objects.get(pk=billing)
    applied = BillingEntitlementState.objects.get(pk=billing)
    return [
        bill.payment_mode,
        bill.external_paid_until,
        applied.revision,
        bill.payment,
        bill.invoice_set.count(),
    ]


def replay(billing):
    state = BillingSyncState.objects.get(pk=billing)
    previous = state.payload
    sync(billing, True)
    state.refresh_from_db()
    for payload in (state.payload, previous):
        code, ack = post_snapshot(payload)
        assert code == 200
        assert timezone.datetime.fromisoformat(ack["snapshot_at"]) == state.snapshot_at
    malformed = {**state.payload, "administrators": True}

    with pytest.raises(SnapshotError, match="Malformed website response"):
        post_snapshot(malformed)


def disabled(billing):
    bill = Billing.objects.get(pk=billing)
    assert allows_local(bill)
    assert bill.payment_mode == "local"
    return bill.payment


def block_payment(billing, service):
    customer = Customer.objects.get()
    Payment.objects.create(
        customer=customer, amount=70, state=Payment.PENDING, extra={"billing": billing}
    )
    with pytest.raises(CommandError, match="outstanding_payment"):
        checkout("reserve", billing, service)


def check_child(key):
    payment = Payment.objects.get(pk=key)
    assert ownership(payment) == Owner.WEBSITE
    before = payment.state
    pending_payments()
    recurring_payments()
    payment.refresh_from_db()
    assert payment.state == before
    assert "billing" not in payment.extra


def release(billing, service):
    assert checkout("release", billing, service, False) == "would_release"
    with pytest.raises(CommandError):
        checkout("release", billing, service)
    # Eager execution runs the queued resolution against the committed receipt.
    assert checkout("release", billing, service) == "already_released"
    assert not CheckoutReservation.objects.exists()


def inactive(billing, enabled=True):
    from wlhosted.integrations.tasks import refresh_recurring_activity  # noqa: PLC0415 - absent before Step 07

    if not Component.objects.exists():
        Component.objects.bulk_create(
            [
                Component(
                    name="Synthetic",
                    slug="synthetic",
                    project=Project.objects.get(),
                    vcs="git",
                    repo="https://foo.invalid/repo.git",
                    filemask="po/*.po",
                    file_format="po",
                )
            ]
        )
    component = Component.objects.get()
    if enabled:
        component.add_alert("RepositoryChanges")
        component.alert_set.update(timestamp=timezone.now() - timedelta(days=181))
    else:
        component.alert_set.all().delete()
    refresh_recurring_activity()
    evidence = BillingSyncState.objects.get(pk=billing).payload["recurring_activity"]
    assert bool(evidence["findings"]) == enabled


def missing_project(billing, empty):
    project = Project.objects.get()
    if empty:
        project.delete()
    else:
        project.defined_groups.get(name="Administration").user_set.clear()
    return sync(billing, True)


def deferred():
    billing, _ = seed("trial")
    Billing.objects.filter(pk=billing).update(expiry=timezone.now() - timedelta(days=1))
    settings.PAYMENT_SNAPSHOT_ENABLED = True
    command("sync_hosted_billings", str(billing))
    assert not Customer.objects.exists()


def conflict(billing):
    bill = Billing.objects.get(pk=billing)
    other = Customer.objects.create(origin=get_origin(), user_id=99)
    payment = Payment.objects.create(
        customer=other, state=Payment.PROCESSED, amount=70, extra={"billing": billing}
    )
    bill.payment["all"].append(str(payment.pk))
    bill.save(update_fields=["payment"])
    command("sync_hosted_billings", str(billing))
    assert BillingSyncState.objects.get(pk=billing).association_conflict


def plan(billing):
    return Billing.objects.get(pk=billing).plan.slug


def control(create=False):
    """Observe an unrelated local billing and the immutable historical payments."""
    if create:
        Billing.objects.create(
            plan=Plan.objects.get(slug="40k"),
            customer_name="Control",
            state=Billing.STATE_TRIAL,
            expiry=timezone.now() + timedelta(days=10),
        )
        Customer.objects.create(name="Control", origin=get_origin(), user_id=999)
    control_bill = Billing.objects.get(customer_name="Control")
    return [
        control_bill.payment_mode,
        control_bill.payment,
        control_bill.state,
        control_bill.expiry,
        Customer.objects.filter(name="Control", user_id=999).count(),
        list(
            Payment.objects.filter(extra__billing__isnull=False)
            .order_by("pk")
            .values_list("pk", "state", "recurring", "repeat_id", "amount", "extra")
        ),
    ]


def revoke_owner(billing):
    bill = Billing.objects.get(pk=billing)
    bill.workspace.get_owners_group().user_set.clear()
    sync(billing, True)


def outage(billing):
    state = capture(billing)
    with pytest.raises(RetrySnapshot):
        deliver(state)
    state.refresh_from_db()
    assert state.snapshot_at != state.acknowledged_at


def reserved(billing):
    bill = Billing.objects.get(pk=billing)
    assert not allows_local(bill)
    before = Payment.objects.count()
    recurring_payments()
    assert Payment.objects.count() == before


def split_payers():
    billing, keys = seed()
    other = Customer.objects.create(origin=get_origin(), user_id=321)
    Payment.objects.filter(pk=keys[-1]).update(customer=other)
    settings.PAYMENT_SNAPSHOT_ENABLED = True
    settings.PAYMENT_WEBSITE_CHECKOUT_ENABLED = True
    with pytest.raises(CommandError):
        checkout("register", billing)
    assert not BillingSyncState.objects.get(pk=billing).customer_id
    assert not CheckoutReservation.objects.exists()


def local_renewal(billing, keys):
    assert disabled(billing) == {"all": keys, "recurring": keys[0]}
    recurring_payments()
    child = Payment.objects.exclude(pk__in=keys).get()
    assert ownership(child) == Owner.HOSTED
    assert str(child.repeat_id) == keys[0]
    assert child.state == Payment.PROCESSED, child.state
    bill = Billing.objects.get(pk=billing)
    assert bill.invoice_set.count() == 3
    assert bill.invoice_set.latest("start").payment["pk"] == str(child.pk)
    recurring_payments()
    assert Payment.objects.count() == 3
    return str(child.pk)


def defaults(*, previous):
    declared = HostedConf._meta.defaults
    for name in (
        "PAYMENT_CHECKOUT_PAUSED",
        "PAYMENT_WEBSITE_CHECKOUT_ENABLED",
        "PAYMENT_SNAPSHOT_ENABLED",
        "PAYMENT_ENTITLEMENT_ENABLED",
        "PAYMENT_RECURRING_ACTIVITY_ENABLED",
    ):
        if (
            previous
            and name == "PAYMENT_RECURRING_ACTIVITY_ENABLED"
            and name not in declared
        ):
            continue
        assert declared[name] is False, name
        assert getattr(settings, name) is False, name


def ownership_evidence(billing, keys):
    assert disabled(billing) == {"all": keys, "recurring": keys[0]}
    assert not CheckoutReservation.objects.exists()
    assert not BillingEntitlementState.objects.exists()
    return payment_evidence(keys)


def payment_evidence(keys):
    assert Payment.objects.count() == len(keys)
    rows = []
    for key in keys:
        payment = Payment.objects.get(pk=key)
        assert ownership(payment) == Owner.HOSTED
        assert payment.state == Payment.PROCESSED
        rows.append(
            [
                payment.pk,
                payment.repeat_id,
                payment.recurring,
                payment.amount,
                payment.extra,
            ]
        )
    return rows


def reservation_evidence(billing, keys):
    reserved(billing)
    return CheckoutReservation.objects.values().get(pk=billing), payment_evidence(keys)
