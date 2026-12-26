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
import logging
import uuid
from itertools import batched
from typing import TYPE_CHECKING

from appconf import AppConf
from dateutil.relativedelta import relativedelta
from django.conf import settings
from django.db import models, transaction
from django.db.models.aggregates import Max
from django.db.models.signals import post_save, pre_save
from django.dispatch.dispatcher import receiver
from django.utils import timezone
from weblate.auth.models import TeamMembership, User
from weblate.billing.models import (
    Billing,
    BillingEvent,
    Invoice,
    Plan,
    get_payment_log_details,
    get_plan_change_log_details,
)
from weblate.utils.decorators import disable_for_loaddata

from wlhosted.integrations.ownership import (
    WEBSITE_MARKERS,
    Owner,
    ownership,
    payment_billing_id,
)
from wlhosted.integrations.utils import get_origin
from wlhosted.payments.models import Customer, Payment, get_period_delta

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime


SYNC_QUERY_BATCH_SIZE = 1000
PAYMENT_QUERY_BATCH_SIZE = 1000


def end_interval(payment: Payment, start: datetime) -> datetime:
    return start + get_period_delta(payment.extra["period"])


def add_billing_owner(billing: Billing, user: User) -> None:
    billing.workspace.add_owner(user)


def billing_owner_memberships() -> models.QuerySet[TeamMembership]:
    return TeamMembership.objects.unlimited().filter(
        user__is_active=True,
        user__is_bot=False,
        group__roles__permissions__codename="workspace.edit_members",
    )


def get_billing_owners(billing: Billing) -> models.QuerySet[User]:
    memberships = billing_owner_memberships().filter(
        group__defining_workspace_id=billing.workspace_id
    )
    return User.objects.filter(pk__in=memberships.values("user_id")).order()


def checkout_billings(user: User) -> models.QuerySet[Billing]:
    if not settings.PAYMENT_SNAPSHOT_ENABLED:
        return Billing.objects.for_user(user)
    memberships = billing_owner_memberships().filter(user=user)
    return Billing.objects.filter(
        workspace_id__in=memberships.values("group__defining_workspace_id")
    ).order_by("state")


def purchasable_billings(user: User) -> models.QuerySet[Billing]:
    return (
        checkout_billings(user)
        .filter(
            payment_mode=Billing.PaymentMode.LOCAL, external_paid_until__isnull=True
        )
        .exclude(pk__in=CheckoutReservation.objects.values("pk"))
        .exclude(pk__in=BillingEntitlementState.objects.values("pk"))
    )


def normalize_payment_pk(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except (AttributeError, TypeError, ValueError):
        return None


def get_billing_payment_pks(
    billing: Billing, invoice_payments: Iterable[object]
) -> Iterable[uuid.UUID]:
    for invoice_payment in invoice_payments:
        if isinstance(invoice_payment, dict) and (
            payment_pk := normalize_payment_pk(invoice_payment.get("pk"))
        ):
            yield payment_pk

    if not isinstance(billing.payment, dict):
        return

    payment_pks = billing.payment.get("all", [])
    if isinstance(payment_pks, list):
        for value in reversed(payment_pks):
            if payment_pk := normalize_payment_pk(value):
                yield payment_pk

    if payment_pk := normalize_payment_pk(billing.payment.get("recurring")):
        yield payment_pk


def get_billing_payment(
    payment_pks: Iterable[uuid.UUID], customer: Customer | None
) -> Payment | None:
    for payment_pk_batch in batched(payment_pks, PAYMENT_QUERY_BATCH_SIZE):
        payments = {
            payment.pk: payment
            for payment in Payment.objects.filter(pk__in=payment_pk_batch)
            .exclude(WEBSITE_MARKERS)
            .select_related("customer")
        }
        for payment_pk in payment_pk_batch:
            payment = payments.get(payment_pk)
            if payment is None:
                continue
            if customer is not None and payment.customer_id != customer.pk:
                return None
            if not payment.customer.name:
                return None
            return payment
    return None


def sync_billing_customer_name(
    billing_id: int, customer: Customer | None = None
) -> None:
    with transaction.atomic():
        try:
            billing = Billing.objects.select_for_update().get(pk=billing_id)
        except Billing.DoesNotExist:
            return
        invoice_payments = (
            Invoice.objects.filter(billing_id=billing.pk)
            .order_by("-start", "-pk")
            .values_list("payment", flat=True)
            .iterator(chunk_size=SYNC_QUERY_BATCH_SIZE)
        )
        payment = get_billing_payment(
            get_billing_payment_pks(billing, invoice_payments), customer
        )
        if payment is not None and billing.customer_name != payment.customer.name:
            billing.customer_name = payment.customer.name
            billing.save(update_fields=["customer_name"])


def sync_billing_customer_names(customer: Customer | None = None) -> None:
    if customer is not None and not customer.name:
        return

    last_billing_id = 0
    while billings := list(
        Billing.objects.filter(pk__gt=last_billing_id).order_by("pk")[
            :SYNC_QUERY_BATCH_SIZE
        ]
    ):
        last_billing_id = billings[-1].pk
        for billing in billings:
            invoice_payments = (
                Invoice.objects.filter(billing_id=billing.pk)
                .order_by("-start", "-pk")
                .values_list("payment", flat=True)
                .iterator(chunk_size=SYNC_QUERY_BATCH_SIZE)
            )
            payment = get_billing_payment(
                get_billing_payment_pks(billing, invoice_payments), customer
            )
            if payment is not None and billing.customer_name != payment.customer.name:
                sync_billing_customer_name(billing.pk, customer)


def legacy_payment(payment: Payment) -> bool:
    return (
        not settings.PAYMENT_SNAPSHOT_ENABLED
        or str(payment.pk) in settings.PAYMENT_LEGACY_PAYMENT_IDS
    )


def matches_billing_customer(payment: Payment) -> bool:
    if ownership(payment) != Owner.HOSTED or payment.customer.origin != get_origin():
        return False
    if legacy_payment(payment):
        return True
    target = payment_billing_id(payment.extra.get("billing"))
    return (
        target is not None
        and BillingSyncState.objects.filter(
            pk=target,
            association_conflict=False,
            customer_id=payment.customer_id,
            deleted=False,
        ).exists()
    )


def can_access_payment(user: User, payment: Payment) -> bool:
    if ownership(payment) != Owner.HOSTED:
        return False
    if legacy_payment(payment):
        return payment.customer.user_id == user.pk
    return (
        matches_billing_customer(payment)
        and checkout_billings(user).filter(pk=payment.extra.get("billing")).exists()
    )


def get_payment_user(payment: Payment) -> User | None:
    if payment.repeat_id:
        return None
    user_id = payment.extra.get("hosted_purchaser")
    if user_id is None and legacy_payment(payment):
        user_id = payment.customer.user_id
    return User.objects.filter(pk=user_id).first()


def get_rejected_payment_log_plan(payment: Payment, billing: Billing) -> Plan:
    plan_id = payment.extra.get("plan")
    if not plan_id:
        return billing.plan
    plan = Plan.objects.filter(pk=plan_id).first()
    if plan is not None:
        return plan

    # Historical rejections can outlive the plan. Only reconstruct it for display.
    name = (
        billing.billinglog_set.filter(
            event=BillingEvent.PAYMENT_INITIATED,
            details__payment_id=str(payment.pk),
            details__plan__id=plan_id,
        )
        .values_list("details__plan__name", flat=True)
        .first()
    )
    return Plan(pk=plan_id, name=name or f"#{plan_id}")


def get_hosted_payment_log_details(
    payment: Payment,
    plan: Plan,
    outcome: str,
    *,
    reason: str = "",
) -> dict[str, object]:
    return get_payment_log_details(
        payment.pk,
        plan,
        payment.extra.get("period", ""),
        automatic=bool(payment.repeat_id),
        outcome=outcome,
        reason=reason,
    )


def rejected_payment_billing(
    payment: Payment, billing: Billing | None, state: BillingSyncState | None
) -> Billing | None:
    if "billing" not in payment.extra:
        return None
    reference = hashlib.sha256(payment.pk.bytes).hexdigest()[:16]
    logger = logging.getLogger(__name__)
    if billing is None:
        if payment_billing_id(payment.extra["billing"]) is None:
            logger.error("Rejected Hosted payment %s: invalid billing tag", reference)
        else:
            logger.info(
                "Rejected Hosted payment %s: billing deleted or missing", reference
            )
        return None
    if not legacy_payment(payment):
        if state and state.deleted:
            logger.info(
                "Rejected Hosted payment %s: billing deleted or missing", reference
            )
            return None
        if not state or state.customer_id is None:
            logger.warning(
                "Rejected Hosted payment %s: customer association missing", reference
            )
            return None
        if state.association_conflict or state.customer_id != payment.customer_id:
            logger.error("Rejected Hosted payment %s: customer mismatch", reference)
            return None
    return billing


def lock_payment_billing(
    target: int | None, payment: Payment
) -> tuple[Billing | None, BillingSyncState | None]:
    """Lock the billing and its payer association before the shared payment."""
    if target is None:
        return None, None
    billing = (
        Billing.objects.select_for_update(of=("self",))
        .select_related("plan")
        .filter(pk=target)
        .first()
    )
    if not billing or legacy_payment(payment):
        return billing, None
    return billing, BillingSyncState.objects.select_for_update().filter(
        pk=target
    ).first()


@transaction.atomic(using="payments_db")
def log_rejected_payment(
    payment: Payment, *, user: User | None = None
) -> Payment | None:
    """Lock billing before payment, committing the log before its shared marker."""
    if ownership(payment) != Owner.HOSTED:
        return None
    with transaction.atomic():
        target = payment_billing_id(payment.extra.get("billing"))
        billing, state = lock_payment_billing(target, payment)
        fresh = Payment.objects.select_for_update().filter(pk=payment.pk).first()
        if (
            not fresh
            or fresh.state != Payment.REJECTED
            or ownership(fresh) != Owner.HOSTED
            or fresh.customer_id != payment.customer_id
            or fresh.customer.origin != get_origin()
            or ("billing" in fresh.extra) != ("billing" in payment.extra)
            or type(fresh.extra.get("billing"))
            is not type(payment.extra.get("billing"))
            or fresh.extra.get("billing") != payment.extra.get("billing")
            or (user is not None and "billing" in fresh.extra and target is None)
            or (user is not None and not can_access_payment(user, fresh))
        ):
            return None
        if fresh.extra.get("billing_rejection_logged"):
            return fresh
        target_billing = rejected_payment_billing(fresh, billing, state)
        if target_billing is not None:
            record_rejection(fresh, target_billing)
    fresh.extra = {**fresh.extra, "billing_rejection_logged": True}
    fresh.save(update_fields=["extra"])
    return fresh


def record_rejection(payment: Payment, billing: Billing) -> None:
    payment_id = str(payment.pk)
    if not billing.billinglog_set.filter(
        event=BillingEvent.PAYMENT_REJECTED, details__payment_id=payment_id
    ).exists():
        billing.billinglog_set.create(
            event=BillingEvent.PAYMENT_REJECTED,
            summary=f"Payment rejected via {payment.pk}",
            details=get_hosted_payment_log_details(
                payment,
                get_rejected_payment_log_plan(payment, billing),
                "rejected",
                reason=payment.details.get("reject_reason", ""),
            ),
            user=get_payment_user(payment),
        )


def record_billing_payment(billing: Billing, payment: Payment) -> None:
    from wlhosted.integrations.authority import allows_local  # noqa: PLC0415

    if ownership(payment) != Owner.HOSTED or not allows_local(billing):
        raise ValueError("Invalid Hosted settlement")
    # A repeat must not undo cancellation or replace a newer checkout.
    if payment.repeat_id:
        if billing.is_terminated:
            billing.payment.pop("recurring", None)
    elif payment.recurring:
        billing.payment["recurring"] = payment.pk
    else:
        billing.payment.pop("recurring", None)
    billing.payment.setdefault("all", []).append(payment.pk)


def hold_accepted_payment(payment: Payment, reason: str) -> None:
    payment.extra = {**payment.extra, "hosted_reconciliation_required": True}
    payment.save(update_fields=["extra"])
    logging.getLogger(__name__).warning(
        "Review payment received for %s (reference %s)",
        reason,
        hashlib.sha256(payment.pk.bytes).hexdigest()[:16],
    )


def check_settlement_customer(payment: Payment, state: BillingSyncState | None) -> bool:
    """Hold only a confirmed mismatch. Missing or disputed links can recover."""
    if legacy_payment(payment):
        return True
    if (
        not state
        or state.deleted
        or state.association_conflict
        or not state.customer_id
    ):
        return False
    if state.customer_id == payment.customer_id:
        return True
    if Customer.objects.filter(pk=state.customer_id, origin=get_origin()).exists():
        hold_accepted_payment(payment, "billing customer mismatch")
    return False


@transaction.atomic(using="payments_db")
def handle_received_payment(payment: Payment) -> Billing | None:  # noqa: PLR0911
    """
    Commit coverage and its receipt before committing PROCESSED.

    Acquire the billing lock before the payment lock even though the payments
    transaction outlives the Hosted transaction. Never trust a stale callback.
    """
    from wlhosted.integrations.authority import allows_local  # noqa: PLC0415

    if ownership(payment) != Owner.HOSTED:
        return None
    target = payment_billing_id(payment.extra.get("billing"))
    with transaction.atomic():
        billing, state = lock_payment_billing(target, payment)
        fresh = Payment.objects.select_for_update().get(pk=payment.pk)
        if (
            fresh.state != Payment.ACCEPTED
            or ownership(fresh) != Owner.HOSTED
            or fresh.customer_id != payment.customer_id
            or fresh.customer.origin != get_origin()
            or fresh.extra != payment.extra
            or payment_billing_id(fresh.extra.get("billing")) != target
            or fresh.extra.get("hosted_reconciliation_required")
        ):
            return None
        if "billing" in fresh.extra and target is None:
            hold_accepted_payment(fresh, "invalid billing tag")
            payment.extra = fresh.extra
            return None
        receipt = HostedSettlement.objects.filter(pk=fresh.pk).first()
        if receipt:
            if receipt.customer_id != fresh.customer_id or (
                target is not None and receipt.billing_id != target
            ):
                return None
            billing = Billing.objects.filter(pk=receipt.billing_id).first()
        elif "billing" in fresh.extra and (
            billing is None or not allows_local(billing)
        ):
            hold_accepted_payment(fresh, "protected or missing billing")
            payment.extra = fresh.extra
            return None
        else:
            if not check_settlement_customer(fresh, state):
                payment.extra = fresh.extra
                return None
            billing = _apply_payment(fresh, billing)
            if billing is None:
                return None
            HostedSettlement.objects.create(
                payment_id=fresh.pk,
                billing_id=billing.pk,
                customer_id=fresh.customer_id,
            )
    fresh.state = Payment.PROCESSED
    fresh.save(update_fields=["state"])
    payment.state = fresh.state
    return billing


def _apply_payment(payment: Payment, billing: Billing | None) -> Billing | None:  # noqa: PLR0912
    plan: Plan | None = None
    if plan_id := payment.extra.get("plan"):
        # Needed for new payments only
        plan = Plan.objects.get(pk=plan_id)
    plan_change_details = {}
    late_renewal = False
    if billing is not None:
        late_renewal = bool(payment.repeat_id) and billing.is_terminated
        if late_renewal:
            logging.getLogger(__name__).warning(
                "Review automatic payment %s received after billing %s terminated",
                payment.pk,
                billing.pk,
            )
        elif billing.removal:
            from wlhosted.integrations.tasks import notify_paid_removal  # noqa: PLC0415

            notify_paid_removal.delay(billing.id)
        if not late_renewal:
            billing.removal = None
            billing.state = Billing.STATE_ACTIVE
        if plan is not None:
            old_plan = billing.plan
            if (old_plan_id := billing.plan_id) and old_plan_id != plan.pk:
                plan_change_details = get_plan_change_log_details(old_plan, plan)
            billing.plan = plan
        if payment.customer.name and billing.customer_name != payment.customer.name:
            billing.customer_name = payment.customer.name
    elif plan is not None:
        billing = Billing.objects.create(
            state=Billing.STATE_ACTIVE,
            plan=plan,
            customer_name=payment.customer.name,
        )
        user = User.objects.get(pk=payment.customer.user_id)
        add_billing_owner(billing, user)
        billing.billinglog_set.create(event=BillingEvent.CREATED, user=user)
    else:
        return None

    record_billing_payment(billing, payment)
    billing.save()
    payment_details = get_hosted_payment_log_details(payment, billing.plan, "received")
    if late_renewal:
        payment_details["review_required"] = True
    payment_details.update(plan_change_details)
    billing.billinglog_set.create(
        event=BillingEvent.PAYMENT,
        summary=f"Billing paid via {payment.pk}",
        details=payment_details,
        user=get_payment_user(payment),
    )

    start = billing.invoice_set.aggregate(Max("end"))["end__max"]
    if start is not None:
        start += relativedelta(days=1)
    else:
        start = timezone.now()

    Invoice.objects.create(
        billing=billing,
        start=start,
        end=end_interval(payment, start),
        amount=float(payment.vat_amount),
        currency=Invoice.CURRENCY_EUR,
        ref=payment.invoice,
        payment={"pk": str(payment.pk)},
    )

    return billing


class HostedConf(AppConf):
    CHECKOUT_PAUSED = False
    WEBSITE_CHECKOUT_ENABLED = False
    WEBSITE_URL = "https://weblate.org"
    SNAPSHOT_ENABLED = False
    RECURRING_ACTIVITY_ENABLED = False
    ENTITLEMENT_ENABLED = False
    LEGACY_PAYMENT_IDS = ()
    REDIRECT_URL = "https://weblate.org/{language}/payment/{uuid}/"
    ENABLED = True

    class Meta:
        prefix = "PAYMENT"


class BillingEntitlementState(models.Model):
    # Keep the service binding and revision even after billing deletion.
    billing_id = models.PositiveIntegerField(primary_key=True)
    service_id = models.PositiveBigIntegerField()
    subscription_id = models.PositiveBigIntegerField()
    revision = models.PositiveBigIntegerField()
    payload = models.JSONField()
    applied_at = models.DateTimeField()

    def __str__(self) -> str:
        return str(self.pk)


class BillingSyncState(models.Model):
    service_id = models.PositiveBigIntegerField(null=True, db_index=True)
    association_conflict = models.BooleanField(default=False)
    # The last snapshot must outlive a cascading billing deletion.
    billing_id = models.PositiveIntegerField(primary_key=True)
    customer_id = models.PositiveIntegerField(null=True)
    acknowledged_at = models.DateTimeField(null=True)
    snapshot_at = models.DateTimeField(null=True)
    payload = models.JSONField(default=dict)
    deleted = models.BooleanField(default=False)

    def __str__(self) -> str:
        return str(self.pk)


class UserSyncState(models.Model):
    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="hosted_sync_state"
    )
    updated = models.DateTimeField(auto_now=True, db_index=True)

    class Meta:
        verbose_name = "User sync state"
        verbose_name_plural = "User sync states"

    def __str__(self) -> str:
        return self.user.username


def get_user_sync_profile(user: User) -> dict[str, object]:
    return {
        "username": user.username,
        "last_name": user.last_name,
        "email": user.email,
        "active": user.is_active,
        "is_active": user.is_active,
    }


def normalize_user_sync_changes(changes: dict[str, object]) -> dict[str, object]:
    result = changes.copy()
    if "is_active" in result:
        result["active"] = result["is_active"]
    elif "active" in result:
        result["is_active"] = result["active"]
    return result


def get_user_sync_payload(
    user: User, changes: dict[str, object] | None = None
) -> dict[str, object]:
    profile = get_user_sync_profile(user)
    return {
        "provider": "https://hosted.weblate.org/idp/metadata",
        "external_id": str(user.pk),
        "profile": profile,
        "changes": normalize_user_sync_changes(changes) if changes else profile,
    }


def queue_user_sync(user: User, changes: dict[str, object] | None = None) -> None:
    from wlhosted.integrations.tasks import notify_user_change  # noqa: PLC0415

    if user.is_anonymous or not settings.PAYMENT_SECRET:
        return
    UserSyncState.objects.update_or_create(
        user=user, defaults={"updated": timezone.now()}
    )
    payload = get_user_sync_payload(user, changes)
    transaction.on_commit(lambda: notify_user_change.delay(payload))


@receiver(pre_save, sender=User)
@disable_for_loaddata
def prepare_user_changes(
    sender: type[User],
    instance: User,
    update_fields: frozenset[str] | None = None,
    **kwargs: object,
) -> None:
    if instance.is_anonymous:
        return
    instance._billing_admin_changed = False
    fields = ("username", "last_name", "email", "is_active")
    changed = {}

    if instance.pk:
        try:
            old = User.objects.get(pk=instance.pk)
        except User.DoesNotExist:
            instance._wlhosted_sync_changes = None
            return
        instance._billing_admin_changed = any(
            (update_fields is None or field in update_fields)
            and getattr(old, field) != getattr(instance, field)
            for field in ("is_active", "is_bot")
        )
        for field in fields:
            if (update_fields is None or field in update_fields) and getattr(
                old, field
            ) != getattr(instance, field):
                changed[field] = getattr(instance, field)
    instance._wlhosted_sync_changes = changed or None


@receiver(post_save, sender=User)
@disable_for_loaddata
def propagate_user_changes(
    sender: type[User],
    instance: User,
    created: bool = False,
    update_fields: frozenset[str] | None = None,
    **kwargs: object,
) -> None:
    if created:
        queue_user_sync(instance)
        return
    changes = getattr(instance, "_wlhosted_sync_changes", None)
    if changes:
        if update_fields is not None:
            instance = User.objects.get(pk=instance.pk)
        queue_user_sync(instance, changes)


@receiver(pre_save, sender=Customer)
@disable_for_loaddata
def prepare_customer_name_change(
    sender, instance, update_fields=None, using=None, **kwargs
):
    instance._wlhosted_customer_name_changed = False
    if not instance.pk or (update_fields is not None and "name" not in update_fields):
        return
    try:
        old_name = (
            Customer.objects.using(using or "payments_db")
            .values_list("name", flat=True)
            .get(pk=instance.pk)
        )
    except Customer.DoesNotExist:
        return
    instance._wlhosted_customer_name_changed = old_name != instance.name


@receiver(post_save, sender=Customer)
@disable_for_loaddata
def propagate_customer_name(sender, instance, created=False, using=None, **kwargs):
    if created or not getattr(instance, "_wlhosted_customer_name_changed", False):
        return
    transaction.on_commit(
        lambda: sync_billing_customer_names(instance), using=using or "payments_db"
    )


class CheckoutReservation(models.Model):
    """The financial lock survives deletion, lost responses and rollout pauses."""

    billing_id = models.PositiveIntegerField(primary_key=True)
    service_id = models.PositiveIntegerField(unique=True)
    customer_id = models.PositiveIntegerField()
    workspace_id = models.UUIDField()
    created = models.DateTimeField(auto_now_add=True)
    reason = models.TextField()
    first_purchase = models.BooleanField()
    release_id = models.UUIDField(null=True)
    release_snapshot_at = models.DateTimeField(null=True)

    def __str__(self) -> str:
        return f"{self.billing_id} / {self.service_id}"


class CheckoutAudit(models.Model):
    billing_id = models.PositiveIntegerField(db_index=True)
    service_id = models.PositiveIntegerField()
    customer_id = models.PositiveIntegerField()
    workspace_id = models.UUIDField()
    action = models.CharField(max_length=32)
    reason = models.TextField()
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return f"{self.billing_id} / {self.action}"


class HostedSettlement(models.Model):
    """Idempotency receipt committed with the local invoice and coverage."""

    payment_id = models.UUIDField(primary_key=True)
    billing_id = models.PositiveIntegerField()
    customer_id = models.PositiveIntegerField()
    created = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return str(self.payment_id)


from wlhosted.integrations import signals  # noqa: E402, F401
