# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Exercise website reconstruction, checkout and renewal management."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

import provider
import pytest
from django.apps import apps
from django.conf import settings
from django.core.cache import cache
from django.core.mail.backends.filebased import EmailBackend
from django.core.management import CommandError
from django.core.signing import loads
from django.db import connection, connections, transaction
from django.db.models.fields.files import FieldFile
from django.http import HttpResponse
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import activate as set_language
from weblate_web import exchange_rates
from weblate_web import settings as website_settings
from weblate_web.crm.models import Interaction
from weblate_web.hosted_entitlements import send_snapshot
from weblate_web.invoices.models import Discount, Invoice, InvoiceKind
from weblate_web.management.commands.recurring_payments import Command
from weblate_web.models import HostedEntitlementPublication, Service, Subscription
from weblate_web.payments.backends import ThePay2Card
from weblate_web.payments.models import Customer, Payment
from weblate_web.remote import ACTIVITY_CACHE_KEY
from worker import command


def connect(url):
    cache.set(ACTIVITY_CACHE_KEY, {"daily_activity": [], "projects": []}, timeout=None)
    exchange_rates.CACHE_DIR = Path(settings.MEDIA_ROOT).parent / "rates"

    command("collectstatic", interactive=False, verbosity=0)
    settings.HOSTED_ENTITLEMENTS_API = url + "/hosted/api/entitlements/"


def activate(billing, service, recurring=False, first=False):
    pair = {(service, billing)}
    assert Service.objects.get(pk=service).customer.owners.exists()
    params = {
        "billing": billing,
        "format": "json",
        "hosted_inventory": Path(settings.MEDIA_ROOT).parent / "inventory.json",
    }

    def run(name, **kwargs):
        return json.loads(command(name, **params, **kwargs))["results"][0]["status"]

    if recurring:
        settings.HOSTED_RECURRING_ALLOWLIST = pair
        name = "activate_hosted_recurring"
    else:
        if not first:
            reconstruct(run)
        name = "activate_hosted_checkout"
    params.update(service=service, reason="Step 08")
    assert run(name) == "would_activate"
    assert run(name, apply=True) == "activated"
    assert run(name, apply=True) == "already_activated"
    if not recurring:
        configure(billing, service)
        if first:
            assert not Subscription.objects.exists()
            return None
        command("reconcile_hosted_entitlements", billing=billing)
    return state()


def reconstruct(run):
    for opts in ({}, {"apply": True}, {"verify": True}, {"apply": True}):
        status = run("reconstruct_hosted_subscriptions", **opts)
        if opts.get("verify"):
            assert status == "synchronized"


def state():
    pub = HostedEntitlementPublication.objects.get()
    return [
        pub.status,
        pub.revision,
        pub.acknowledged_revision,
        Subscription.objects.get().expires,
        Payment.objects.count(),
    ]


def configure(billing, service):
    pair = {(service, billing)}
    settings.HOSTED_ENTITLEMENTS_ALLOWLIST = pair
    settings.HOSTED_ENTITLEMENTS_ENABLED = True
    settings.HOSTED_CHECKOUT_ALLOWLIST = pair
    settings.HOSTED_CHECKOUT_ENABLED = True


def schedule(mode="paid", enabled=True):
    settings.HOSTED_RECURRING_ENABLED = enabled
    provider.mode = mode
    if mode == "settle":
        provider.settle()
    command("recurring_payments")
    command("process_payments")
    return (
        provider.history(),
        state(),
        list(
            Payment.objects.filter(extra__hosted_automatic=True).values_list(
                "state", "paid_invoice_id"
            )
        ),
    )


def reconcile(fault=None):
    if fault is None:
        command("reconcile_hosted_entitlements")
        return state()

    diagnostic = {"offline": "ConnectionError", "lost": "Timeout"}[fault]
    publication = HostedEntitlementPublication.objects.get()
    attempts = publication.attempts
    with (
        patch.object(provider, "fault", fault),
        pytest.raises(
            CommandError, match=r"^Hosted entitlement reconciliation needs attention\.$"
        ),
    ):
        command("reconcile_hosted_entitlements")
    publication.refresh_from_db()
    assert publication.attempts == attempts + 1
    assert publication.diagnostic == diagnostic
    assert publication.status == "pending"
    assert publication.lease_until is None
    assert publication.next_attempt > timezone.now()
    return state()


def contract():
    pub = HostedEntitlementPublication.objects.get()
    payload = {**pub.desired, "revision": pub.revision}
    assert send_snapshot(payload).detail == "unchanged"
    assert send_snapshot({**payload, "subscription": 9999}).status == "conflict"
    assert send_snapshot({**payload, "revision": "invalid"}).status == "failed"
    if pub.revision > 1:
        assert (
            send_snapshot({**payload, "revision": pub.revision - 1}).status
            == "conflict"
        )


def renewal(billing, service, enabled=True):
    configure(billing, service)
    settings.HOSTED_RECURRING_ALLOWLIST = {(service, billing)} if enabled else set()


def verify(key, parent, outcome="renewed"):
    from weblate_web.models import HostedRecurringAuthority, HostedRenewalAttempt  # noqa: PLC0415 - absent before Step 07

    attempt = HostedRenewalAttempt.objects.get()
    child = attempt.payment
    assert str(child.pk) == key and str(child.repeat_id) == parent
    assert attempt.submitted and not attempt.withdrawn
    assert child.paid_invoice_id
    assert Invoice.objects.get(kind=InvoiceKind.INVOICE).pk == child.paid_invoice_id
    assert child.extra["hosted_checkout"] and child.extra["hosted_automatic"]
    assert child.extra["hosted_generation"] == attempt.generation
    record = HostedRecurringAuthority.objects.get()
    if outcome == "renewed":
        assert str(record.source_id) == parent
    else:
        assert record.source_id is None
        assert record.generation == attempt.generation + 1
    if outcome == "review":
        assert child.state == Payment.ACCEPTED
        assert child.details["hosted_checkout_review"] == "inconsistent_checkout"
        assert Subscription.objects.get().payment_id != child.pk
        return child.paid_invoice_id
    assert child.state == Payment.PROCESSED
    assert Subscription.objects.get().payment_id == child.pk
    assert len(list(Path(settings.EMAIL_FILE_PATH).glob("*"))) > 0
    return child.paid_invoice_id


def account():
    set_language("en")
    service = Service.objects.get(hosted_billing__isnull=False)
    client = Client(enforce_csrf_checks=True)
    client.force_login(service.customer.owners.get())
    url = reverse("subscription-hosted", args=[service.hosted_billing])
    response = client.get(url)
    assert response.status_code == 200, (
        response.status_code,
        url,
        response.get("Location"),
    )
    return client, url, response


def cancel():
    client, url, _ = account()
    response = client.post(
        url,
        {
            "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
            "cancel_renewal": "1",
        },
    )
    assert response.status_code == 302


def purchase(package="hosted:40k-m", authorize=True, withdraw=False):
    Customer.objects.update(
        name="Synthetic",
        country="US",
        email="owner@example.com",
        address="1 Test",
        city="Test",
        postcode="12345",
    )
    client, url, response = account()
    data = {
        "plan": package,
        "version": response.context["version"],
        "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
    }
    if authorize:
        data["authorize"] = "yes"
    assert client.post(url, data).status_code == 302
    payment = Payment.objects.get(state=Payment.NEW)
    if withdraw:
        token = client.get(url).context["pending_token"]
        assert token
        for _ in range(2):
            assert (
                client.post(
                    url,
                    {
                        "cancel_renewal": token,
                        "csrfmiddlewaretoken": data["csrfmiddlewaretoken"],
                    },
                ).status_code
                == 302
            )
    return complete_purchase(payment)


def complete_purchase(payment):
    with transaction.atomic():
        backend = ThePay2Card(payment)
        backend.initiate(None, "", "http://127.0.0.1/complete")
    with transaction.atomic():
        payment.refresh_from_db()
        payment.get_payment_backend().complete(None)
    command("process_payments")
    payment.refresh_from_db()
    assert payment.state == Payment.PROCESSED
    return str(payment.pk)


def disabled():
    assert not settings.HOSTED_ENTITLEMENTS_ENABLED
    assert not settings.HOSTED_CHECKOUT_ENABLED
    if hasattr(settings, "HOSTED_RECURRING_ENABLED"):
        assert not settings.HOSTED_RECURRING_ENABLED
        assert not apps.get_model(
            "weblate_web", "HostedRecurringAuthority"
        ).objects.exists()
    assert not HostedEntitlementPublication.objects.exists()
    return Payment.objects.count()


def interrupted_release(get_response):
    def middleware(request):
        response = get_response(request)
        marker = Path(settings.MEDIA_ROOT).parent / "lose-release"
        if (
            marker.exists()
            and request.path == "/api/hosted/"
            and response.status_code == 200
        ) and "release_checkout" in loads(
            request.POST["payload"],
            key=settings.PAYMENT_SECRET,
            salt="weblate.hosted",
        ):
            marker.unlink()
            return HttpResponse(status=503)
        return response

    return middleware


def race(winner, loser):
    """Hold the first transaction until PostgreSQL confirms the second is waiting."""
    locked = Event()
    waiting = Event()
    contender = None

    def observe(execute, sql, params, many, context):
        nonlocal contender
        if (
            not waiting.is_set()
            and Service._meta.db_table in sql
            and "FOR UPDATE" in sql
        ):
            contender = connection.connection.info.backend_pid
            waiting.set()
        return execute(sql, params, many, context)

    def compete():
        try:
            assert locked.wait(15)
            with connection.execute_wrapper(observe):
                return loser()
        finally:
            connections.close_all()

    def hold(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not locked.is_set() and sql.startswith(
            f'INSERT INTO "{Payment._meta.db_table}"'
        ):
            locked.set()
            assert waiting.wait(15)
            deadline = monotonic() + 15
            with connection.cursor() as cursor:
                while True:
                    cursor.execute(
                        "SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))",
                        [contender],
                    )
                    if cursor.fetchone()[0]:
                        break
                    assert monotonic() < deadline, "Expected competing row lock"
        return result

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(compete)
        with connection.execute_wrapper(hold):
            first = winner()
        second = future.result(timeout=30)
    assert locked.is_set() and waiting.is_set()
    return first, second


def parallel(order, parent):
    from weblate_web import hosted_recurring  # noqa: PLC0415 - absent before Step 07
    from weblate_web.models import HostedRenewalAttempt  # noqa: PLC0415 - absent before Step 07

    settings.HOSTED_RECURRING_ENABLED = True
    client, url, response = account()
    data = {
        "plan": "hosted:40k-m",
        "version": response.context["version"],
        "csrfmiddlewaretoken": client.cookies["csrftoken"].value,
    }
    provider.mode = "pending"
    service = Service.objects.get(hosted_billing__isnull=False)
    assert hosted_recurring.eligible(
        hosted_recurring.management(service), timezone.now()
    )

    def checkout():
        return client.post(url, data)

    def renew():
        command("recurring_payments")

    if order == "manual-first":

        def prepare_competing():
            return Command.prepare_renewal(
                Subscription.objects.get(), timezone.now(), None
            )

        result, prepared = race(checkout, prepare_competing)
        assert prepared is None
    elif order == "automatic-first":
        _, result = race(renew, checkout)
    else:
        race(renew, renew)

    payment = Payment.objects.get(extra__hosted_checkout=True)
    assert not hosted_recurring.clear_obligations(service, None)
    assert payment.draft_invoice_id == Invoice.objects.get(kind=InvoiceKind.DRAFT).pk
    assert payment.extra["service"] == service.pk
    key = str(payment.pk)
    if order == "manual-first":
        assert result.status_code == 302 and result.url == payment.get_absolute_url()
        assert payment.state == Payment.NEW and payment.repeat_id is None
        assert not HostedRenewalAttempt.objects.exists()
        assert not provider.history()["posts"]
        provider.mode = "paid"
        complete_purchase(payment)
        parent = None
    else:
        if order == "automatic-first":
            assert result.status_code == 200
            assert result.context["payment"] == payment
            assert result.context["invoice"] == payment.draft_invoice
        assert payment.state == Payment.PENDING
        assert HostedRenewalAttempt.objects.get().payment_id == payment.pk
        schedule("settle")
        verify(key, parent)
    payment.refresh_from_db()
    assert payment.state == Payment.PROCESSED
    assert Invoice.objects.get(kind=InvoiceKind.INVOICE).pk == payment.paid_invoice_id
    assert Subscription.objects.get().payment_id == payment.pk
    assert provider.history()["posts"] == [[key, parent, 7000, "EUR"]]
    return key


def prepare():
    settings.HOSTED_RECURRING_ENABLED = True
    child, _ = Command.prepare_renewal(Subscription.objects.get(), timezone.now(), None)
    assert not provider.history()["posts"]
    return str(child.pk)


def source():
    from weblate_web.models import HostedRecurringAuthority  # noqa: PLC0415 - absent before Step 07

    return HostedRecurringAuthority.objects.get().source_id


def archive(failure=None):
    from weblate_web.models import HostedNoticeArchive, HostedRecurringAuthority  # noqa: PLC0415 - absent before Step 07

    with ExitStack() as stack:
        if failure:
            target = {
                "attachment": (FieldFile, "save"),
                "interaction": (Interaction.objects, "create"),
                "mail": (EmailBackend, "send_messages"),
            }
            stack.enter_context(patch.object(*target[failure], side_effect=OSError))
        command("recurring_payments")
    record = HostedRecurringAuthority.objects.get()
    archives = HostedNoticeArchive.objects.filter(
        event__evidence__kind="hosted_inactive"
    )
    if failure == "mail":
        assert not archives.exists() and not record.disable_at
        return None
    item = archives.get()
    if failure:
        assert item.last_error.startswith(failure + ":") and record.disable_at
        assert bool(item.interaction_id) == (failure == "attachment")
    else:
        assert item.completed and item.interaction.attachment.size > 0
    return [item.event.customer_sent, record.disable_at, item.interaction_id]


def merge():
    from weblate_web.models import HostedRecurringAuthority  # noqa: PLC0415 - absent before Step 07

    original = Customer.objects.get()
    old_id = original.pk
    before = HostedRecurringAuthority.objects.get()
    target = Customer.objects.create(origin=original.origin, user_id=-1)
    target.merge(original)
    after = HostedRecurringAuthority.objects.get()
    assert after.activation.customer_id == old_id
    assert after.evidence == before.evidence and after.source_id == before.source_id


def price():
    customer = Service.objects.get().customer
    customer.country = "CZ"
    customer.discount = Discount.objects.create(percents=10, description="Reviewed")
    customer.save()
    log, _, _ = schedule()
    assert log["posts"][0][2:] == [7623, "EUR"]
    payment = Payment.objects.get(extra__hosted_automatic=True)
    assert int(payment.paid_invoice.total_amount * 100) == 7623


def owners():
    return Service.objects.get().customer.owners.count()


def legacy():
    assert not Subscription.objects.exists()
    return provider.history()["posts"]


def defaults(*, previous):
    for config in (website_settings, settings):
        assert config.PAYMENT_HOSTED_PRE_CUTOVER_COMPATIBILITY is False
        assert config.HOSTED_CHECKOUT_ENABLED is False
        assert config.HOSTED_ENTITLEMENTS_ENABLED is False
        assert not config.HOSTED_CHECKOUT_ALLOWLIST
        assert not config.HOSTED_ENTITLEMENTS_ALLOWLIST
        if not previous or hasattr(config, "HOSTED_RECURRING_ENABLED"):
            assert config.HOSTED_RECURRING_ENABLED is False
            assert not config.HOSTED_RECURRING_ALLOWLIST
