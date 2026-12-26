# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import connection
from django.db.models import F
from django.utils.translation import get_language
from weblate.billing.models import Billing

from wlhosted.data import SUPPORTED_LANGUAGES
from wlhosted.integrations.models import (
    BillingEntitlementState,
    BillingSyncState,
    CheckoutReservation,
    get_billing_owners,
)
from wlhosted.integrations.ownership import payment_billing_id

if TYPE_CHECKING:
    from weblate.auth.models import User


def lock_service(service_id: int) -> None:
    """Serialize claims across reservation and entitlement tables before either row exists."""
    if connection.vendor == "postgresql":
        # Negative keys keep the full positive website service ID range.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s::bigint)", [-service_id])


class Authority(StrEnum):
    LOCAL = "local"
    RESERVED = "reserved"
    EXTERNAL = "external"
    INCONSISTENT = "inconsistent"


def authority(billing: Billing) -> Authority:
    lock = CheckoutReservation.objects.filter(pk=billing.pk).first()
    applied = BillingEntitlementState.objects.filter(pk=billing.pk).first()
    if not lock and billing.payment_mode == Billing.PaymentMode.EXTERNAL:
        return Authority.EXTERNAL
    if billing.payment_mode == Billing.PaymentMode.LOCAL:
        if applied or billing.external_paid_until is not None:
            return Authority.INCONSISTENT
        if not lock:
            return Authority.LOCAL
        result = Authority.RESERVED
    elif billing.payment_mode == Billing.PaymentMode.EXTERNAL:
        if not lock or not applied or applied.service_id != lock.service_id:
            return Authority.INCONSISTENT
        result = Authority.EXTERNAL
    else:
        return Authority.INCONSISTENT
    return reserved_authority(billing, lock, result)


def reserved_authority(
    billing: Billing, lock: CheckoutReservation, result: Authority
) -> Authority:
    if (
        lock.release_id
        or lock.workspace_id != billing.workspace_id
        or BillingSyncState.objects.filter(service_id=lock.service_id)
        .exclude(pk=billing.pk)
        .exists()
        or not BillingSyncState.objects.filter(
            pk=billing.pk,
            service_id=lock.service_id,
            customer_id=lock.customer_id,
            deleted=False,
            association_conflict=False,
            # Newer snapshots can be in flight, including after a lost ACK.
            # Only navigation requires acknowledgement of the latest one.
            acknowledged_at__lte=F("snapshot_at"),
        ).exists()
    ):
        return Authority.INCONSISTENT
    return result


def allows_local(billing: Billing) -> bool:
    """Core policy for locked mutations, reminders and authorization changes."""
    return authority(billing) == Authority.LOCAL


def checkout_url(billing: Billing, user: User) -> str | None:
    if (
        not (
            (
                settings.PAYMENT_WEBSITE_CHECKOUT_ENABLED
                and settings.PAYMENT_SNAPSHOT_ENABLED
                and settings.PAYMENT_ENTITLEMENT_ENABLED
            )
            or (
                settings.PAYMENT_RECURRING_ACTIVITY_ENABLED
                and authority(billing) == Authority.EXTERNAL
            )
        )
        or authority(billing) not in {Authority.RESERVED, Authority.EXTERNAL}
        or not get_billing_owners(billing).filter(pk=user.pk).exists()
    ):
        return None
    sync = BillingSyncState.objects.filter(
        pk=billing.pk, deleted=False, association_conflict=False
    ).first()
    if (
        not sync
        or not sync.service_id
        or not sync.customer_id
        or not sync.snapshot_at
        or sync.acknowledged_at != sync.snapshot_at
    ):
        return None
    if (
        sync.payload.get("workspace_id") != str(billing.workspace_id)
        or sync.payload.get("payment_mode") != billing.payment_mode
    ):
        return None
    if billing.payment_mode == Billing.PaymentMode.LOCAL:
        if sync.payload.get("website_checkout_service") != sync.service_id:
            return None
    elif not BillingEntitlementState.objects.filter(
        pk=billing.pk, service_id=sync.service_id
    ).exists():
        return None
    language = get_language()
    if language not in SUPPORTED_LANGUAGES:
        language = "en"
    return f"{settings.PAYMENT_WEBSITE_URL.rstrip('/')}/{language}/subscription/hosted/{billing.pk}/"


def local_target(extra: dict) -> bool:
    """Check under the parent lock, including repeats of an untagged purchase."""
    if "billing" not in extra:
        return True
    target = payment_billing_id(extra["billing"])
    if target is None:
        return False
    billing = Billing.objects.select_for_update().filter(pk=target).first()
    return billing is not None and allows_local(billing)
