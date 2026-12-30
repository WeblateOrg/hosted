# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check actual pytest selection before any scenario starts."""

import os

import pytest


def pytest_collection_finish(session):
    expected = os.environ.get("REQUIRED_SCENARIOS")
    if expected:
        names = [item.name for item in session.items]
        missing = set(expected.split()) - set(names)
        if missing or len(names) != len(set(names)):
            raise pytest.UsageError(
                f"Duplicate or missing scenarios: {sorted(missing)}"
            )
        for item in session.items:
            if item.get_closest_marker("xfail"):
                raise pytest.UsageError(f"Unexpected xfail: {item.name}")
