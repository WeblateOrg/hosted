# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError
from weblate.billing.models import Billing

from wlhosted.integrations.checkout import Blocked, operate, release_status
from wlhosted.integrations.snapshots import SnapshotError

if TYPE_CHECKING:
    from argparse import ArgumentParser


class Command(BaseCommand):
    help = "Manage one website checkout reservation. Changes require --apply."

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "action", choices=("status", "register", "reserve", "release", "recover")
        )
        parser.add_argument("--billing", required=True, type=int)
        parser.add_argument("--service", type=int, default=0)
        parser.add_argument("--reason", default="")
        parser.add_argument("--format", choices=("text", "json"), default="text")
        parser.add_argument("--apply", action="store_true")

    def handle(
        self,
        *args: str,
        action: str,
        billing: int,
        service: int,
        reason: str,
        apply: bool,
        **options: object,
    ) -> None:
        try:
            data = operate(action, billing, service, reason.strip(), apply=apply)
        except (Blocked, Billing.DoesNotExist, IntegrityError, SnapshotError) as exc:
            code = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
            if options["format"] == "json":
                self.stdout.write(
                    json.dumps(
                        {
                            "status": "blocked",
                            "billing": billing,
                            "service": service,
                            "error": code,
                            **(
                                release_status(billing)
                                if action in {"release", "recover"}
                                else {}
                            ),
                        }
                    )
                )
            raise CommandError(code) from exc
        self.stdout.write(
            json.dumps(data, sort_keys=True)
            if options["format"] == "json"
            else " ".join(f"{key}={value}" for key, value in data.items())
        )
