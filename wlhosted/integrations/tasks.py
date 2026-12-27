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

import logging
from datetime import timedelta
from itertools import batched
from typing import TYPE_CHECKING

from celery.schedules import crontab
from django.conf import settings
from django.core.signing import dumps
from django.db import OperationalError, transaction
from django.db.models import F, Q
from django.utils import timezone
from weblate.accounts.notifications import send_notification_email
from weblate.billing.models import Billing, BillingEvent
from weblate.billing.tasks import remove_single_billing
from weblate.utils.celery import app
from weblate.utils.requests import fetch_url

from wlhosted.integrations.authority import allows_local
from wlhosted.integrations.billing_evidence import (
    billing_registration,
    deferred_candidates,
)
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    CheckoutReservation,
    handle_received_payment,
    log_rejected_payment,
    sync_billing_customer_names,
)
from wlhosted.integrations.ownership import WEBSITE_MARKERS, Owner, ownership
from wlhosted.integrations.snapshots import (
    RetrySnapshot,
    capture,
    deliver,
    lookup_billings,
)
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Payment, date_format, get_period_delta

if TYPE_CHECKING:
    from celery import Celery

LOGGER = logging.getLogger(__name__)


def guard_queued_removal(call):
    """Recheck the deadline under the same lock as entitlement application."""

    @transaction.atomic
    def guarded(task, billing_id: int) -> None:
        billing = Billing.objects.select_for_update().get(pk=billing_id)
        if not allows_local(billing) and (
            billing.is_terminated
            or billing.removal is None
            or billing.removal > timezone.now()
        ):
            return
        call(task, billing_id)

    return guarded


# Weblate 2026.12.2 only rechecks paid active billings. A queued task can
# otherwise delete projects after termination cancelled the removal deadline.
remove_single_billing.add_around("__call__", guard_queued_removal)


@app.task
def pending_payments() -> None:
    rejected = (
        Payment.objects.filter(customer__origin=get_origin(), state=Payment.REJECTED)
        .filter(
            Q(extra__billing_rejection_logged=False)
            | ~Q(extra__has_key="billing_rejection_logged")
        )
        .exclude(WEBSITE_MARKERS)
    )
    for payment in rejected:
        log_rejected_payment(payment)
    payments = (
        Payment.objects.filter(customer__origin=get_origin(), state=Payment.ACCEPTED)
        .filter(
            Q(extra__hosted_reconciliation_required=False)
            | ~Q(extra__has_key="hosted_reconciliation_required")
        )
        .exclude(WEBSITE_MARKERS)
    )
    for payment in payments:
        handle_received_payment(payment)


@app.task
@transaction.atomic
def notify_paid_removal(billing_id: int) -> None:
    billing = Billing.objects.select_for_update().get(pk=billing_id)
    if not allows_local(billing):
        return
    for user in billing.get_notify_users():
        billing.billinglog_set.create(
            event=BillingEvent.EMAIL, summary="Billing paid", user=user
        )
        send_notification_email(
            user.profile.language,
            [user.email],
            "billing_paid",
            context={"billing": billing},
            info=str(billing),
        )


@app.task
def recurring_payments() -> None:
    for pk in (
        Billing.objects.filter(
            state=Billing.STATE_ACTIVE,
            payment_mode=Billing.PaymentMode.LOCAL,
            payment__has_key="recurring",
        )
        .values_list("pk", flat=True)
        .iterator()
    ):
        repeat_billing(pk)
    pending_payments()


def repeat_billing(pk: int) -> None:
    to_repeat: list[Payment] = []
    with transaction.atomic(), transaction.atomic(using="payments_db"):
        cutoff = timezone.now().date() + timedelta(days=1)
        for billing in (
            Billing.objects.filter(
                pk=pk,
                state=Billing.STATE_ACTIVE,
                payment_mode=Billing.PaymentMode.LOCAL,
            )
            .select_for_update()
            .prefetch()
        ):
            if (
                not allows_local(billing)
                or "recurring" not in billing.payment
                or not billing.plan.price
            ):
                # No recurring payment
                continue
            last_invoice = billing.invoice_set.order_by("-start")[0]
            if last_invoice.end > cutoff:
                # Billing is still paid
                continue
            if not billing.ordered_projects:
                # There are no projects associated
                continue
            # Skip projects without admins
            if not any(project.all_admins for project in billing.ordered_projects):
                continue

            original = Payment.objects.select_for_update().get(
                pk=billing.payment["recurring"]
            )
            if ownership(original) != Owner.HOSTED:
                continue

            if settings.PAYMENT_SNAPSHOT_ENABLED and (
                original.customer.origin != get_origin()
                or not BillingSyncState.objects.filter(
                    pk=billing.pk, customer_id=original.customer_id
                ).exists()
            ):
                LOGGER.error(
                    "Cannot renew billing %s with payment %s: customer mismatch",
                    billing.pk,
                    original.pk,
                )
                continue

            start_date = last_invoice.end + timedelta(days=1)
            end_date = start_date + get_period_delta(original.extra["period"])

            description = f"Weblate hosting ({billing.plan.name}) [{date_format(start_date)} - {date_format(end_date)}]"

            repeated = original.repeat_payment(
                amount=billing.plan.price
                if original.extra["period"] == "m"
                else billing.plan.yearly_price,
                description=description,
                amount_fixed=False,
                billing=billing.pk,
                plan=None,
            )
            if not repeated:
                # Remove recurring flag
                del billing.payment["recurring"]
                billing.save()
                billing.billinglog_set.create(
                    event=BillingEvent.DISABLED_RECURRING,
                    summary=f"Payment {original.pk} could not be repeated",
                )
            else:
                to_repeat.append(repeated)

    # Trigger remotely
    for repeated in to_repeat:
        repeated.trigger_remotely()


@app.task
def notify_user_change(payload, changes=None, create=None) -> None:
    if not settings.PAYMENT_SECRET:
        return
    if not isinstance(payload, dict):
        payload = {
            "username": payload,
            "create": create or {},
            "changes": changes or {},
        }
    fetch_url(
        "POST",
        f"{settings.PAYMENT_WEBSITE_URL.rstrip('/')}/api/user/",
        data={
            "payload": dumps(
                payload,
                key=settings.PAYMENT_SECRET,
                salt="weblate.user",
            )
        },
        timeout=60,
    )


@app.task
def sync_customer_names() -> None:
    sync_billing_customer_names()


@app.on_after_finalize.connect
def setup_periodic_tasks(sender: Celery, **kwargs: object) -> None:
    sender.add_periodic_task(
        crontab(hour=3, minute=0),
        reconcile_hosted_billings.s(),
        name="sync-hosted-billings",
    )
    if settings.PAYMENT_RECURRING_ACTIVITY_ENABLED:
        sender.add_periodic_task(
            300, refresh_recurring_activity.s(), name="refresh-recurring-activity"
        )
    sender.add_periodic_task(300, pending_payments.s(), name="pending-payments")
    sender.add_periodic_task(
        crontab(hour=8, minute=0), recurring_payments.s(), name="recurring-payments"
    )
    sender.add_periodic_task(
        crontab(hour=8, minute=0),
        sync_customer_names.s(),
        name="sync-customer-names",
    )


def needs_reclassification(state: BillingSyncState) -> bool:
    registration = state.payload.get("registration")
    if registration is None:
        return True
    if registration != "create" or state.customer_id:
        return False
    # A queued snapshot can predate Libre deferral or a change of plan.
    billing = Billing.objects.select_related("plan").filter(pk=state.pk).first()
    return billing is None or billing_registration(billing) != "create"


@app.task(
    autoretry_for=(RetrySnapshot, OperationalError), retry_backoff=True, max_retries=8
)
def send_hosted_snapshot(billing_id: int) -> None:
    if not settings.PAYMENT_SNAPSHOT_ENABLED:
        return
    state = BillingSyncState.objects.get(pk=billing_id)
    if state.snapshot_at and (
        not state.acknowledged_at or state.acknowledged_at < state.snapshot_at
    ):
        if not state.deleted and needs_reclassification(state):
            # Reclassify work queued before the website supported deferred registration.
            sync_hosted_billing.delay(billing_id)
            return
        deliver(state)


@app.task(
    autoretry_for=(OperationalError, RetrySnapshot), retry_backoff=True, max_retries=8
)
def sync_hosted_billing(billing_id: int | list[int]) -> None:
    if not settings.PAYMENT_SNAPSHOT_ENABLED:
        return
    ids = [billing_id] if isinstance(billing_id, int) else billing_id
    linked = set(
        BillingSyncState.objects.filter(
            pk__in=ids, customer_id__isnull=False
        ).values_list("pk", flat=True)
    )
    candidates = deferred_candidates(
        list(
            Billing.objects.filter(
                pk__in=set(ids) - linked,
                payment_mode=Billing.PaymentMode.LOCAL,
            ).select_related("plan")
        )
    )
    evidence = lookup_billings(candidates) if candidates else {}
    for pk in ids:
        # An unfinished attempt cannot establish a payer. Settlement will resync.
        if evidence.get(str(pk)) in {"none", "outstanding"}:
            continue
        capture_hosted_snapshot.delay(pk)


@app.task(
    autoretry_for=(OperationalError, RetrySnapshot), retry_backoff=True, max_retries=8
)
def capture_hosted_snapshot(billing_id: int) -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED and capture(billing_id):
        send_hosted_snapshot.delay(billing_id)


@app.task
def refresh_recurring_activity() -> None:
    if (
        settings.PAYMENT_SNAPSHOT_ENABLED
        and settings.PAYMENT_RECURRING_ACTIVITY_ENABLED
    ):
        for pk in (
            Billing.objects.filter(
                payment_mode=Billing.PaymentMode.EXTERNAL,
                pk__in=CheckoutReservation.objects.filter(release_id=None).values("pk"),
            )
            .filter(pk__in=BillingEntitlementState.objects.values("pk"))
            .values_list("pk", flat=True)
            .iterator(chunk_size=200)
        ):
            capture_hosted_snapshot.delay(pk)


@app.task
def reconcile_hosted_billings() -> None:
    if settings.PAYMENT_SNAPSHOT_ENABLED:
        for ids in batched(
            Billing.objects.order_by("pk").values_list("pk", flat=True).iterator(), 200
        ):
            sync_hosted_billing.delay(list(ids))
        for billing_id in (
            BillingSyncState.objects.exclude(pk__in=Billing.objects.values("pk"))
            .filter(
                Q(deleted=False)
                | Q(acknowledged_at__isnull=True)
                | Q(acknowledged_at__lt=F("snapshot_at"))
            )
            .values_list("pk", flat=True)
            .iterator()
        ):
            sync_hosted_billing.delay(billing_id)
