# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

# ruff: noqa: INP001 -- Executed with pytest from the separate website checkout.
"""Run explicitly with the website test environment. See README.rst."""

from __future__ import annotations

import json
import os
from datetime import timedelta
from pathlib import Path

from django.db import transaction
from django.utils.dateparse import parse_datetime
from weblate_web import test_hosted_release as website


class WebsiteReleaseContract(website.MergedReleaseTest):
    def post(self, action, request, status=200):
        response = website.signed(self.client, {action: request})
        self.assertEqual(response.status_code, status, response.content)
        if status == 200:
            self.exchanges.append([action, request, status, response.json()])

    def test_contract(self):
        self.merge()
        self.prepare()
        self.release["snapshot"]["deleted"] = False
        self.exchanges = []
        self.post("check_checkout_release", self.check)
        for outcome in ("rejected", "activated", "published", "released"):
            with self.subTest(outcome=outcome), transaction.atomic():
                self.exercise(outcome)
                transaction.set_rollback(True)
        Path(os.environ["HOSTED_RELEASE_CONTRACT"]).write_text(
            json.dumps(self.exchanges), encoding="utf-8"
        )

    def exercise(self, outcome):
        if outcome == "released":
            self.post("release_checkout", self.release)
            self.post("release_checkout", self.release)
        elif outcome == "activated":
            website.HostedCheckoutActivation.objects.create(
                service=self.service,
                billing=42,
                customer_id=self.service.customer_id,
                workspace_id=self.check["workspace_id"],
                reason="test",
                evidence={},
            )
        elif outcome == "published":
            website.HostedEntitlementPublication.objects.create(
                billing=42, service_id=self.service.pk, desired={}
            )
        else:
            payment = website.Payment.objects.create(
                customer=self.service.customer,
                amount=70,
                state=website.Payment.PENDING,
                extra={"billing": 40},
            )
            self.post("release_checkout", self.release, 409)
            payment.delete()
        snapshot = self.release["snapshot"]
        stamp = parse_datetime(snapshot["snapshot_at"]) + timedelta(seconds=1)
        self.post(
            "resolve_checkout_release",
            {
                **self.release,
                "snapshot": {
                    **snapshot,
                    "administrators": [],
                    "website_checkout_service": self.service.pk,
                    "snapshot_at": stamp.isoformat(),
                },
            },
        )
        self.assertEqual(website.HostedCheckoutRelease.objects.get().outcome, outcome)
        self.assertEqual(website.Payment.objects.get().extra["billing"], 40)
        if outcome != "released":
            self.post("release_checkout", self.release, 409)
