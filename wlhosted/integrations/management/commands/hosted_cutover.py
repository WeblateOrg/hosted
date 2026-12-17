# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from django.core.management.base import BaseCommand, CommandError

from wlhosted.integrations.cutover import inventory, recover

if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(BaseCommand):
    help = "Inventory Hosted billing cutover evidence or recover reviewed payment references."

    def add_arguments(self, parser: ArgumentParser) -> None:
        modes = parser.add_subparsers(dest="mode", required=True)
        report = modes.add_parser("inventory")
        report.add_argument("--format", choices=("text", "json"), default="text")
        repair = modes.add_parser("recover")
        repair.add_argument("--reviewed", required=True, type=Path)
        repair.add_argument("--apply", action="store_true")

    def handle(
        self,
        *args: str,
        mode: str,
        reviewed: Path | None = None,
        apply: bool = False,
        **options: object,
    ) -> None:
        if mode == "recover":
            if reviewed is None:
                raise CommandError("--reviewed is required.")
            try:
                records = json.loads(reviewed.read_text())
                pairs = [
                    (item["billing"], UUID(item["payment"]), item["customer"])
                    for item in records
                ]
            except OSError as exc:
                raise CommandError(f"Cannot read {reviewed}: {exc}") from exc
            except (KeyError, TypeError, AttributeError, ValueError) as exc:
                raise CommandError(
                    'Expected a JSON array of {"billing": ID, "payment": "UUID", "customer": ID} records.'
                ) from exc
            if not isinstance(records, list) or not all(
                type(pk) is int and type(payer) is int for pk, _, payer in pairs
            ):
                raise CommandError(
                    "Expected a list of billing IDs, payment UUIDs and reviewed customer IDs."
                )
            for line in recover(sorted(set(pairs)), apply=apply):
                self.stdout.write(line)
            return
        data = inventory()
        if options["format"] == "json":
            self.stdout.write(json.dumps(data, sort_keys=True))
            return
        self.stdout.write(f"Hosted inventory at {data['generated_at']}")
        for row in data["billings"]:
            self.stdout.write(f"Billing {row['id']}: {json.dumps(row, sort_keys=True)}")
        for payment in data["outstanding"]:
            self.stdout.write(
                f"Outstanding {payment['state']} payment {payment['payment']} (billing {payment['billing']}, customer {payment['customer']}, legacy candidate: {payment['legacy_candidate']}, reconciliation required: {payment['reconciliation_required']})"
            )
