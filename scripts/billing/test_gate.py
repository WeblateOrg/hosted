# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Guard against silent reductions in required acceptance coverage."""

from xml.etree import ElementTree as ET

import pytest
from billing_integration import COMPATIBILITY, FULL, validate_report


@pytest.mark.parametrize(
    ("required", "missing"),
    [
        (FULL, "test_merge"),
        (FULL, "test_failure[unavailable]"),
        (COMPATIBILITY, "test_compatibility[previous-website]"),
    ],
)
def test_missing(tmp_path, required, missing):
    report = tmp_path / "report.xml"
    suite = ET.Element("testsuite")
    for name in required:
        if name != missing:
            ET.SubElement(suite, "testcase", name=name)
    ET.ElementTree(suite).write(report)
    with pytest.raises(SystemExit, match="Missing required tests") as error:
        validate_report(report, required, scenarios=True)
    assert missing in str(error.value)


@pytest.mark.parametrize("problem", ["skipped", "duplicate"])
def test_invalid_result(tmp_path, problem):
    report = tmp_path / "report.xml"
    suite = ET.Element("testsuite")
    case = ET.SubElement(suite, "testcase", name="test_renewal")
    if problem == "duplicate":
        suite.append(case)
    else:
        ET.SubElement(case, "skipped")
    ET.ElementTree(suite).write(report)
    with pytest.raises(SystemExit, match=r"Duplicate|skipped"):
        validate_report(report, ["test_renewal"], scenarios=True)
