# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from wlhosted.integrations.tasks import reconcile_hosted_billings, sync_hosted_billing


class Command(BaseCommand):
    help = "Queue full Hosted snapshot reconciliation, or synchronize selected billing IDs."

    def add_arguments(self, parser):
        parser.add_argument("billing_ids", type=int, nargs="*")

    def handle(self, *args, **options):
        if not settings.PAYMENT_SNAPSHOT_ENABLED or not settings.PAYMENT_SECRET:
            raise CommandError(
                "Configure PAYMENT_SNAPSHOT_ENABLED and PAYMENT_SECRET first."
            )
        if billing_ids := options["billing_ids"]:
            for billing_id in billing_ids:
                sync_hosted_billing.delay(billing_id)
        else:
            reconcile_hosted_billings.delay()
