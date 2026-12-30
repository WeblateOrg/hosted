# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Run the Step 08 billing gates against three local Git repositories."""

from __future__ import annotations

import argparse
import os
import secrets
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "scripts/billing"
PREVIOUS = {
    "hosted": "49fc1d8da51fcef186b03cc8edfdb6deb213b37b",
    "website": "13474f1d95885f3abc9846e1a9e89cc43ced29db",
    "weblate": "fdd768e5561de5f1f76d94de0d7872b090315001",
}


# Independent of pytest parametrization so dropping one variant fails the gate.
CONTRACT = ("test_contract", "test_release")
SMOKE = ("test_renewal", "test_purchase[retain]", "test_purchase[withdraw]")
FULL = (
    *CONTRACT,
    *SMOKE,
    "test_outstanding",
    "test_failure[before]",
    "test_failure[unavailable]",
    "test_failure[reject]",
    "test_failure[cancel]",
    "test_failure[stale]",
    "test_failure[missing]",
    "test_failure[excluded]",
    "test_failure[yearly]",
    "test_deferred",
    "test_concurrent[manual-first]",
    "test_concurrent[automatic-first]",
    "test_concurrent[two-schedulers]",
    "test_interrupted[resume]",
    "test_interrupted[cancel]",
    "test_notice[attachment]",
    "test_notice[interaction]",
    "test_project[empty]",
    "test_project[no-admin]",
    "test_conflict",
    "test_without_consent[once]",
    "test_without_consent[cancelled]",
    "test_retry_limit",
    "test_merge",
    "test_vat",
    "test_prepaid",
    "test_plans",
    "test_cancel_after_submit[review]",
    "test_cancel_after_submit[processed]",
    "test_snapshot_recovery",
    "test_split_payers",
)
COMPATIBILITY = (
    "test_renewal",
    "test_compatibility_reservation",
    *(
        f"{case}[{deployment}]"
        for case in ("test_compatibility", "test_compatibility_local")
        for deployment in (
            "candidate",
            "previous-website",
            "previous-hosted",
            "previous-both",
        )
    ),
)
GATES = {
    "contract": ("test_contract or test_release", CONTRACT),
    "smoke": ("test_renewal or test_purchase", SMOKE),
    "full": ("not test_compatibility", FULL),
    "compatibility": ("test_compatibility or test_renewal", COMPATIBILITY),
}


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args], text=True).strip()


def checkout(path, ref, dest):
    sha = git(
        path, "rev-parse", "--verify", "--end-of-options", f"{ref or 'HEAD'}^{{commit}}"
    )
    if ref:
        run("git", "clone", "-qn", "--shared", path, dest)
        run("git", "-C", dest, "checkout", "-q", "--detach", sha)
        path = dest
    dirty = bool(git(path, "status", "--porcelain"))
    print(dest.name, sha, "(dirty)" if dirty else "", flush=True)
    return path


def environment(repo, venv, prepared):
    if prepared:
        return prepared.absolute()
    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(venv))
    run(
        "uv", "sync", "--locked", "--dev", "--python", sys.executable, cwd=repo, env=env
    )
    python = venv / "bin/python"
    run("uv", "pip", "install", "--python", python, "time-machine==2.19.0")
    return python


def configure(options, root, env, previous=False):
    prefix = "OLD_" if previous else ""
    repos = {}
    for name in PREVIOUS:
        ref = getattr(options, ("previous_" if previous else "") + name + "_ref")
        repos[name] = checkout(
            getattr(options, name).absolute(), ref, root / (prefix + name)
        )
    if (repos["website"] / "weblate_web/settings_local.py").exists():
        raise SystemExit("Use a website checkout without settings_local.py")
    for side in ("hosted", "website"):
        key = prefix + side.upper()
        python = environment(
            repos[side], root / (key + "-env"), getattr(options, side + "_python")
        )
        paths = [repos[side]]
        if side == "hosted":
            paths.append(repos["weblate"])
        env[key + "_PYTHON"] = str(python)
        env[key + "_PATH"] = os.pathsep.join(map(str, paths))
    return repos


def required(python, repo, env, report, tests, **extra):
    expected = extra.pop("expected", ())
    run(
        python,
        "-m",
        "pytest",
        "-q",
        "-o",
        "addopts=",
        "--tb=short",
        "--junitxml",
        report,
        *tests,
        cwd=repo,
        env={**env, **extra},
    )
    validate_report(report, expected, scenarios="REQUIRED_SCENARIOS" in extra)


def validate_report(report, expected, *, scenarios):
    cases = ET.parse(report).findall(".//testcase")  # noqa: S314 - local pytest report
    names = [case.get("name", "") for case in cases]
    if scenarios:
        if len(set(names)) != len(names):
            raise SystemExit("Duplicate scenario ID")
    else:
        names = [name.split("[")[0] for name in names]
    if missing := set(expected) - set(names):
        raise SystemExit(f"Missing required tests: {sorted(missing)}")
    if not cases or any(case.find("skipped") is not None for case in cases):
        raise SystemExit(f"Missing or skipped required tests in {report.name}")


def contracts(repos, root, env):
    exchange = root / "release.json"
    shared = dict(env, HOSTED_RELEASE_CONTRACT=str(exchange))
    required(
        env["WEBSITE_PYTHON"],
        repos["website"],
        shared,
        root / "producer.xml",
        [
            str(ROOT / "scripts/website_release_contract.py")
            + "::WebsiteReleaseContract::test_contract"
        ],
        DJANGO_SETTINGS_MODULE="weblate_web.settings_test",
        PYTHONPATH=env["WEBSITE_PATH"],
    )
    if not exchange.is_file() or not exchange.stat().st_size:
        raise SystemExit("Missing website release exchanges")
    required(
        env["HOSTED_PYTHON"],
        repos["hosted"],
        shared,
        root / "consumer.xml",
        ["wlhosted/integrations/test_checkout.py::WebsiteContractTest::test_release"],
        DJANGO_SETTINGS_MODULE="wlhosted.settings_test",
        PYTHONPATH=env["HOSTED_PATH"],
    )


def templates(stack, root, env, old):
    prefix = "OLD_" if old else ""
    pair = "s8_" + uuid4().hex + "_"
    env[prefix + "TEMPLATE"] = pair
    for side in ("website", "hosted"):
        key = prefix + side.upper()
        db = pair + side
        run("createdb", db, env=env)
        stack.callback(run, "dropdb", "--force", db, env=env)
        worker_env = dict(
            env,
            SIDE=side,
            PAIR=pair,
            CI_BASE_DIR=str(root),
            PYTHONPATH=env[key + "_PATH"],
        )
        run(env[key + "_PYTHON"], SUITE / "worker.py", "migrate", env=worker_env)


def website_regressions(repo, root, env):
    tests = dict(
        env,
        DJANGO_SETTINGS_MODULE="repository_settings",
        CI_BASE_DIR=str(root),
        PYTHONPATH=env["WEBSITE_PATH"] + os.pathsep + str(SUITE),
    )
    python = env["WEBSITE_PYTHON"]
    run(python, "manage.py", "collectstatic", "--noinput", "-v0", env=tests, cwd=repo)
    files = sorted((repo / "weblate_web").glob("test_hosted*.py"))
    required(
        python,
        repo,
        tests,
        root / "website.xml",
        files,
        expected=[
            "test_parallel_renewals",
            "test_manual_automatic",
            "test_attachment_retry",
            "test_rejection_limit",
        ],
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=["contract", "smoke", "full", "compatibility"])
    parser.add_argument(
        "--scenario", help="pytest -k expression for local investigation"
    )
    for name, rev in PREVIOUS.items():
        parser.add_argument(
            "--" + name,
            type=Path,
            default=ROOT if name == "hosted" else ROOT.parent / name,
        )
        parser.add_argument("--" + name + "-ref")
        parser.add_argument("--previous-" + name + "-ref", default=rev)
    for side in ("website", "hosted"):
        parser.add_argument(
            "--" + side + "-python",
            type=Path,
            help="Use a prepared environment including time-machine",
        )
    options = parser.parse_args()
    host = os.environ.get("PGHOST", "127.0.0.1")
    if host not in ("localhost", "127.0.0.1") and not Path(host).is_absolute():
        parser.error("Use a local PostgreSQL test server")
    with ExitStack() as stack:
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        env = {
            k: os.environ[k]
            for k in ("PATH", "LANG", "PGPORT", "PGPASSWORD")
            if k in os.environ
        }
        env.update(
            HOME=str(root),
            PGHOST=host,
            PGUSER=os.getenv("PGUSER", "postgres"),
            TEST_SECRET=secrets.token_hex(32),
            DJANGO_SETTINGS_MODULE="settings",
        )
        repos = configure(options, root, env)
        if options.suite in ("contract", "full"):
            contracts(repos, root, env)
        templates(stack, root, env, False)
        selection, expected = GATES[options.suite]
        if options.scenario:
            print(
                "Filtered investigation only. Incomplete acceptance evidence.",
                flush=True,
            )
            expected = ()
        if options.suite == "full" and not options.scenario:
            required(
                env["HOSTED_PYTHON"],
                root,
                env,
                root / "gate.xml",
                ["-c", os.devnull, str(SUITE / "test_gate.py")],
                PYTHONPATH=str(SUITE.parent),
                PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
            )
            website_regressions(repos["website"], root, env)
        if options.suite == "compatibility":
            configure(options, root, env, True)
            templates(stack, root, env, True)
        required(
            env["HOSTED_PYTHON"],
            root,
            env,
            root / "integration.xml",
            [
                "-c",
                os.devnull,
                "-s",
                "-v",
                str(SUITE / "scenarios.py"),
                "-k",
                options.scenario or selection,
            ],
            expected=expected,
            REQUIRED_SCENARIOS=" ".join(expected),
            PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
        )


if __name__ == "__main__":
    main()
