# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from enum import StrEnum
from itertools import batched
from typing import TYPE_CHECKING
from unicodedata import decimal

from django.db.models import Q

from wlhosted.payments.models import Payment

if TYPE_CHECKING:
    from collections.abc import Iterable
    from uuid import UUID

WEBSITE_KEYS = {
    "hosted_checkout",
    "hosted_billing",
    "hosted_automatic",
    "hosted_generation",
    "hosted_consent",
}
WEBSITE_MARKERS = Q(extra__has_any_keys=sorted(WEBSITE_KEYS))


class Owner(StrEnum):
    HOSTED = "hosted"
    WEBSITE = "website"
    CONFLICT = "conflict"


def website_instruction(payment: Payment) -> bool:
    extra = payment.extra
    if not payment.repeat_id:
        return "hosted_automatic" not in extra and (
            not payment.recurring
            or (
                payment.recurring in {"m", "y"}
                and extra.get("hosted_consent") == payment.recurring
            )
        )
    return (
        extra.get("hosted_automatic") is True
        and not payment.recurring
        and "hosted_consent" not in extra
        and all(
            type(extra.get(k)) is int and extra[k] > 0
            for k in ("hosted_generation", "subscription")
        )
        and payment.backend == "thepay2-card"
        and payment.repeat is not None
        and payment.repeat.customer_id == payment.customer_id
        and payment.repeat.backend == payment.backend
        and not payment.repeat.repeat_id
        and payment.repeat.state == Payment.PROCESSED
    )


def ownership(payment: Payment) -> Owner:
    extra = payment.extra
    if isinstance(extra, dict):
        if not WEBSITE_KEYS.intersection(extra):
            return Owner.HOSTED
        if (
            extra.get("hosted_checkout") is True
            and not {"billing", "hosted_renewal", "hosted_purchaser"}.intersection(
                extra
            )
            and website_instruction(payment)
            and all(
                type(extra.get(key)) is int and extra[key] > 0
                for key in ("service", "hosted_billing")
            )
        ):
            return Owner.WEBSITE
    logging.getLogger(__name__).error("Conflicting payment ownership")
    return Owner.CONFLICT


def payment_billing_id(value: object) -> int | None:
    """Parse historical routing IDs without changing the original payment tag."""
    if type(value) not in {int, str}:
        return None
    digits = str(value)
    if len(digits) > 10 or not digits.isdecimal():
        return None
    pk = int(digits)
    return pk if 0 < pk < 2**31 else None


def billing_alias(value: object) -> int | None:
    """Identify noncanonical decimal tags for review only, never for routing."""
    if not isinstance(value, str) or not value.isdecimal():
        return None
    # Convert only a bounded suffix after checking every preceding digit.
    if len(value) > 10 and any(map(decimal, value[:-10])):
        return None
    pk = payment_billing_id(value[-10:])
    return pk if str(pk) != value else None


def billing_aliases(ids: set[int]) -> dict[int, set[UUID]]:
    """Collect aliases once per locked billing family or recovery batch."""
    result: dict[int, set[UUID]] = {}
    if not ids:
        return result
    candidates = (
        Payment.objects.filter(extra__billing__regex=r"^0|[^0123456789]")
        .order_by()
        .values_list("pk", "extra__billing")
    )
    for pk, tag in candidates.iterator():
        billing = billing_alias(tag)
        if billing is not None and billing in ids:
            result.setdefault(billing, set()).add(pk)
    return result


def billing_payments(ids: set[int]) -> Q:
    """Discover each financial transition's aliases and repeats afresh."""
    aliases = {pk for group in billing_aliases(ids).values() for pk in group}
    frontier = aliases.copy()
    while frontier:
        children = Payment.objects.filter(repeat_id__in=frontier).values_list(
            "pk", flat=True
        )
        frontier = set(children) - aliases
        aliases.update(frontier)
    return Q(extra__billing__in=[*ids, *map(str, ids)]) | Q(pk__in=aliases)


def excluded_references(keys: Iterable[str]) -> set[str]:
    return {
        str(pk)
        for batch in batched(keys, 400)
        for pk in Payment.objects.filter(WEBSITE_MARKERS, pk__in=batch)
        .order_by()
        .values_list("pk", flat=True)
    }
