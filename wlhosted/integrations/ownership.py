# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import logging
from enum import StrEnum
from itertools import batched
from typing import TYPE_CHECKING

from django.db.models import Q

from wlhosted.payments.models import Payment

if TYPE_CHECKING:
    from collections.abc import Iterable

WEBSITE_MARKERS = Q(extra__has_key="hosted_checkout") | Q(
    extra__has_key="hosted_billing"
)


class Owner(StrEnum):
    HOSTED = "hosted"
    WEBSITE = "website"
    CONFLICT = "conflict"


def ownership(payment: Payment) -> Owner:
    extra = payment.extra
    if isinstance(extra, dict):
        if not {"hosted_checkout", "hosted_billing"}.intersection(extra):
            return Owner.HOSTED
        if (
            extra.get("hosted_checkout") is True
            and not {"billing", "hosted_renewal", "hosted_purchaser"}.intersection(
                extra
            )
            and not payment.repeat_id
            and not payment.recurring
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


def noncanonical_tag(value: object, ids: set[int]) -> bool:
    pk = payment_billing_id(value)
    return pk in ids and str(pk) != str(value)


def billing_payments(ids: set[int], *, include_repeats: bool = False) -> Q:
    """Find canonical tags and legacy aliases that must block a transfer."""
    # Decimal routing also accepts leading zeroes and non-ASCII digits.
    # Avoid database integer casts on arbitrary financial metadata.
    candidates = Payment.objects.filter(
        extra__billing__regex=r"^0|[^0123456789]"
    ).values_list("pk", "extra__billing")
    aliases = {pk for pk, tag in candidates.iterator() if noncanonical_tag(tag, ids)}
    if include_repeats:
        # Collect the whole repeat chain before taking any payment locks.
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
