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
    logging.getLogger(__name__).error(
        "Conflicting payment ownership for %s", payment.pk
    )
    return Owner.CONFLICT


def excluded_references(keys: Iterable[str]) -> set[str]:
    return {
        str(pk)
        for batch in batched(keys, 400)
        for pk in Payment.objects.filter(WEBSITE_MARKERS, pk__in=batch)
        .order_by()
        .values_list("pk", flat=True)
    }
