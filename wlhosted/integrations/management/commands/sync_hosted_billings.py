# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

from typing import TYPE_CHECKING

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from wlhosted.integrations.tasks import reconcile_hosted_billings, sync_hosted_billing

if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(BaseCommand):
    help = "Queue full Hosted snapshot reconciliation, or synchronize selected billing IDs."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("billing_ids", type=int, nargs="*")

    def handle(self, *args: str, billing_ids: list[int], **options: object) -> None:
        if not settings.PAYMENT_SNAPSHOT_ENABLED or not settings.PAYMENT_SECRET:
            raise CommandError(
                "Configure PAYMENT_SNAPSHOT_ENABLED and PAYMENT_SECRET first."
            )
        if billing_ids:
            for billing_id in billing_ids:
                sync_hosted_billing.delay(billing_id)
        else:
            reconcile_hosted_billings.delay()
