# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Cross-process billing acceptance tests."""

import json
import os
import subprocess
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

WORKER = Path(__file__).with_name("worker.py")
START = datetime(2028, 2, 27, 12, tzinfo=UTC)


class Pair:
    def __init__(self, path, stack, old=()):
        self.old = set(old)
        self.stack = stack
        self.workers = {}
        self.now = START
        self.path = path
        self.prefix = "step08_" + uuid4().hex + "_"
        for side in ("website", "hosted"):
            db = self.prefix + side
            subprocess.run(
                [
                    "createdb",
                    "-T",
                    os.environ[("OLD_" if side in self.old else "") + "TEMPLATE"]
                    + side,
                    db,
                ],
                check=True,
            )
            stack.callback(subprocess.run, ["dropdb", "--force", db], check=True)
        self.start("website")
        self.start("hosted")
        self.connect()

    def upgrade(self, side):
        proc = self.workers.pop(side)
        proc.stdin.close()
        assert proc.wait(timeout=10) == 0
        self.old.remove(side)
        self.start(side, migrate=True)
        self.connect()

    def start(self, side, migrate=False):
        key = ("OLD_" if side in self.old else "") + side.upper()
        env = dict(
            os.environ,
            SIDE=side,
            PREVIOUS=str(int(side in self.old)),
            PAIR=self.prefix,
            CI_BASE_DIR=str(self.path),
            START=self.now.isoformat(),
            PYTHONPATH=os.environ[key + "_PATH"],
        )
        cmd = [env[key + "_PYTHON"], str(WORKER)]
        if migrate:
            subprocess.run([*cmd, "migrate"], check=True, env=env)
        proc = subprocess.Popen(
            cmd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.stack.callback(proc.wait, timeout=10)
        self.stack.callback(proc.stdin.close)
        self.workers[side] = proc
        port = self.read(proc)
        setattr(self, side + "_url", f"http://127.0.0.1:{port}")

        def run(action, *args):
            self.now += timedelta(seconds=1)
            for other in self.workers.values():
                if other is not proc:
                    other.stdin.write(
                        json.dumps([self.now.isoformat(), "tick", []]) + "\n"
                    )
                    other.stdin.flush()
                    self.read(other)
            print(side, action, flush=True)
            proc.stdin.write(json.dumps([self.now.isoformat(), action, args]) + "\n")
            proc.stdin.flush()
            return self.read(proc)

        setattr(self, side, run)

    def connect(self):
        self.website("connect", self.hosted_url)
        self.hosted("connect", self.website_url)

    @staticmethod
    def read(proc):
        for line in proc.stdout:
            if line.startswith("RESULT "):
                return json.loads(line[7:])
        raise RuntimeError(f"Worker exited: {proc.wait()}")


@pytest.fixture
def pair(tmp_path):
    with ExitStack() as stack:
        yield Pair(tmp_path, stack)


def reserve(pair, period="m", days=2):
    h = pair.hosted
    billing, keys = h("seed", period, days)
    service = h("register", billing)
    assert h("checkout", "reserve", billing, service, False) == "would_reserve"
    assert h("checkout", "reserve", billing, service) == "reserved"
    assert h("checkout", "reserve", billing, service) == "already_reserved"
    assert h("sync", billing) is None
    h("reserved", billing)
    return billing, service, keys


def transfer(pair, period="m", days=2):
    h, w = pair.hosted, pair.website
    billing, service, keys = reserve(pair, period, days)
    initial = w("activate", billing, service)
    assert initial[:3] == ["acknowledged", 1, 1]
    assert h("inspect_state", billing) == [
        "external",
        initial[3],
        1,
        {"all": keys, "recurring": keys[0]},
        2,
    ]
    activity = h("sync", billing, True)
    assert activity["has_projects"] and activity["has_project_admin"]
    assert activity["revision"] == 1
    assert w("activate", billing, service, True) == initial
    return billing, service, keys


def test_contract(pair):
    billing, _, keys = transfer(pair)
    pair.hosted("replay", billing)
    pair.website("contract")
    assert pair.website("state")[:3] == ["acknowledged", 1, 1]
    [post] = pair.website("schedule", "pending")[0]["posts"]
    assert post[1] == keys[0]
    pair.hosted("check_child", post[0])


def restart(pair, side):
    proc = pair.workers.pop(side)
    proc.stdin.close()
    assert proc.wait(timeout=10) == 0
    pair.start(side)
    pair.connect()


def test_renewal(pair):
    billing, service, keys = transfer(pair)
    h, w = pair.hosted, pair.website
    original = h("control", True)
    assert not w("schedule", "paid", False)[0]["posts"]
    log, initial, children = w("schedule", "after")
    [post] = log["posts"]
    key = post[0]
    assert post == [key, keys[0], 7000, "EUR"]
    assert key in log["accepted"] and len(children) == 1
    h("check_child", key)
    restart(pair, "website")
    w = pair.website
    w("renewal", billing, service)
    log, pending, _ = w("schedule", "pending")
    assert log["lookups"] == [key] and pending == initial
    log, settled, _ = w("schedule", "settle", False)
    assert log["posts"] == [post]
    assert settled == ["pending", 2, 1, "2028-03-28 23:00:00+00:00", 3]
    assert w("reconcile", "offline") == settled
    assert h("inspect_state", billing)[2] == 1
    pair.now += timedelta(minutes=2)
    assert w("reconcile", "lost") == settled
    expected = ["external", settled[3], 2, {"all": keys, "recurring": keys[0]}, 2]
    assert h("inspect_state", billing) == expected
    restart(pair, "website")
    w = pair.website
    w("renewal", billing, service)
    pair.now += timedelta(minutes=6)
    assert w("reconcile") == ["acknowledged", 2, 2, *settled[3:]]
    assert h("sync", billing, True)["revision"] == 2
    w("contract")
    assert w("schedule")[0]["posts"] == [post]
    w("verify", key, keys[0])
    assert h("control") == original
    h("check_child", key)
    assert h("inspect_state", billing) == expected
    print(
        "renewal recovered: 1 POST, 1 settled child, acknowledged revision 2",
        settled[3],
    )


@pytest.mark.parametrize("withdraw", [False, True], ids=["retain", "withdraw"])
def test_purchase(pair, withdraw):
    billing, service, _ = reserve(pair, "trial")
    w = pair.website
    w("activate", billing, service, False, True)
    w("renewal", billing, service)
    key = w("purchase", "hosted:40k-m", True, withdraw)
    assert w("reconcile")[:3] == ["acknowledged", 1, 1]
    assert pair.hosted("sync", billing, True)["revision"] == 1
    w("activate", billing, service, True)
    assert w("source") == (None if withdraw else key)


def test_outstanding(pair):
    billing, _ = pair.hosted("seed")
    service = pair.hosted("register", billing)
    pair.hosted("block_payment", billing, service)


@pytest.mark.parametrize(
    "mode",
    [
        "before",
        "unavailable",
        "reject",
        "cancel",
        "stale",
        "missing",
        "excluded",
        "yearly",
    ],
)
def test_failure(pair, mode):
    billing, service, keys = transfer(pair, "y" if mode == "yearly" else "m")
    w = pair.website
    if mode == "cancel":
        w("cancel")
    elif mode == "stale":
        pair.now += timedelta(minutes=16)
    elif mode == "missing":
        assert pair.hosted("sync", billing) is None
    elif mode == "excluded":
        w("renewal", billing, service, False)
    elif mode == "yearly":
        log, state, _ = w("schedule")
        assert log["posts"][0][1:] == [keys[0], 70000, "EUR"]
        assert state[3] == "2029-02-28 23:00:00+00:00"
        return
    log, initial, _ = w(
        "schedule", mode if mode in {"before", "reject", "unavailable"} else "paid"
    )
    repeated, state, _ = w("schedule")
    assert repeated["posts"] == log["posts"]
    assert initial == state
    if mode in {"before", "reject", "unavailable"}:
        assert len(log["posts"]) == 1
        if mode == "before":
            assert not log["accepted"] and repeated["lookups"]
        return
    assert not log["posts"]


def test_release(pair):
    billing, service, _ = reserve(pair)
    marker = pair.path / "lose-release"
    marker.touch()
    pair.hosted("release", billing, service)
    assert not marker.exists()


deployments = pytest.mark.parametrize(
    "old",
    [(), ("website",), ("hosted",), ("hosted", "website")],
    ids=["candidate", "previous-website", "previous-hosted", "previous-both"],
)


@deployments
def test_compatibility(old, tmp_path):
    with ExitStack() as stack:
        pair = Pair(tmp_path, stack, old)
        billing, keys = pair.hosted("seed", "m")
        assert pair.hosted("disabled", billing) == {"all": keys, "recurring": keys[0]}
        assert pair.website("disabled") == 2
        original = pair.hosted("ownership_evidence", billing, keys)
        service = pair.hosted("register", billing)
        assert pair.hosted("sync", billing) is None
        assert pair.hosted("ownership_evidence", billing, keys) == original
        for side in ("website", "hosted"):
            if side in old:
                pair.upgrade(side)
                assert pair.hosted("disabled", billing)["all"] == keys
                assert pair.website("disabled") == 2
                assert pair.hosted("register", billing) == service
                assert pair.hosted("sync", billing) is None
                assert pair.hosted("ownership_evidence", billing, keys) == original
        assert pair.hosted("checkout", "reserve", billing, service) == "reserved"
        pair.hosted("sync", billing)
        pair.website("activate", billing, service)
        assert pair.hosted("sync", billing, True)["revision"] == 1
        assert not pair.website("schedule", "paid", False)[0]["posts"]
        pair.website("activate", billing, service, True)
        assert len(pair.website("schedule")[0]["posts"]) == 1


def test_deferred(pair):
    pair.hosted("deferred")
    assert pair.website("disabled") == 0


@pytest.mark.parametrize("order", ["manual-first", "automatic-first", "two-schedulers"])
def test_concurrent(pair, order):
    billing, _, keys = transfer(pair)
    key = pair.website("parallel", order, keys[0])
    pair.hosted("check_child", key)
    end = "2028-03-28 23:00:00+00:00"
    expected = ["acknowledged", 2, 2, end, 3]
    assert pair.website("reconcile") == expected
    log, state, _ = pair.website("schedule")
    assert len(log["posts"]) == 1 and state == expected
    assert pair.hosted("inspect_state", billing) == [
        "external",
        end,
        2,
        {"all": keys, "recurring": keys[0]},
        2,
    ]


@pytest.mark.parametrize("cancel", [False, True], ids=["resume", "cancel"])
def test_interrupted(pair, cancel):
    billing, service, _ = transfer(pair)
    key = pair.website("prepare")
    restart(pair, "website")
    pair.website("renewal", billing, service)
    if cancel:
        pair.website("cancel")
    posts = pair.website("schedule")[0]["posts"]
    assert [row[0] for row in posts] == ([] if cancel else [key])


@pytest.mark.parametrize("failure", ["attachment", "interaction"])
def test_notice(pair, failure):
    billing, _, _ = transfer(pair)
    pair.hosted("inactive", billing)
    pair.website("archive", "mail")
    pair.now += timedelta(days=1)
    pair.hosted("inactive", billing)
    sent, deadline, interaction = pair.website("archive", failure)

    def warnings():
        return sum(
            b"Subject: Automatic renewal paused" in msg.read_bytes()
            for msg in (pair.path / "mail").glob("*")
        )

    assert warnings() == 1
    pair.now += timedelta(days=1)
    pair.hosted("inactive", billing)
    recovered = pair.website("archive")
    assert recovered[:2] == [sent, deadline]
    if interaction:
        assert recovered[2] == interaction
    assert warnings() == 1
    if failure == "attachment":
        pair.hosted("inactive", billing, False)
        pair.website("schedule", "paid", False)
        assert pair.website("source")
    else:
        pair.now += timedelta(days=30)
        pair.hosted("inactive", billing)
        assert not pair.website("schedule")[0]["posts"]
        assert not pair.website("source")


@pytest.mark.parametrize("empty", [True, False], ids=["empty", "no-admin"])
def test_project(pair, empty):
    billing, _, _ = transfer(pair)
    activity = pair.hosted("missing_project", billing, empty)
    assert not activity["has_project_admin"]
    assert activity["has_projects"] != empty
    assert not pair.website("schedule")[0]["posts"]


def test_conflict(pair):
    billing, _, _ = transfer(pair)
    pair.hosted("conflict", billing)
    assert not pair.website("schedule")[0]["posts"]


@pytest.mark.parametrize("period", ["once", "cancelled"])
def test_without_consent(pair, period):
    billing, service, keys = reserve(pair, period)
    pair.website("activate", billing, service)
    pair.hosted("sync", billing, True)
    pair.website("activate", billing, service, True)
    assert pair.website("source") is None
    assert not pair.website("schedule")[0]["posts"]
    assert pair.hosted("inspect_state", billing)[3] == {"all": keys}


def test_retry_limit(pair):
    billing, _, _ = transfer(pair, days=3)
    for count in range(1, 4):
        pair.hosted("sync", billing, True)
        posts = pair.website("schedule", "reject")[0]["posts"]
        assert len(posts) == count
        assert pair.website("schedule", "reject")[0]["posts"] == posts
        pair.now += timedelta(days=1)
    assert pair.website("source") is None
    assert len({p[0] for p in posts}) == 3


def test_merge(pair):
    transfer(pair)
    pair.website("merge")
    assert not pair.website("schedule")[0]["posts"]


def test_vat(pair):
    transfer(pair)
    pair.website("price")


def test_prepaid(pair):
    billing, _, keys = transfer(pair)
    new = pair.website("purchase", "hosted:40k", True)
    assert pair.website("source") == new and new != keys[0]
    assert pair.website("reconcile")[1:3] == [2, 2]
    pair.hosted("sync", billing, True)
    assert pair.website("schedule")[0]["posts"] == [[new, None, 70000, "EUR"]]
    pair.website("purchase", "hosted:40k", False)
    assert pair.website("source") is None


def test_plans(pair):
    billing, _, _ = transfer(pair, days=15)
    previous = pair.website("state")
    pair.website("purchase", "hosted:160k-m")
    assert pair.website("reconcile")[3] == previous[3]
    assert pair.hosted("plan", billing) == "160k"
    pair.hosted("sync", billing, True)
    pair.website("purchase", "hosted:40k-m")
    pair.website("reconcile")
    assert pair.hosted("plan", billing) == "160k"
    pair.now += timedelta(days=15)
    pair.website("reconcile")
    assert pair.hosted("plan", billing) == "40k"


@pytest.mark.parametrize("outcome", ["review", "processed"])
def test_cancel_after_submit(pair, outcome):
    billing, _, keys = transfer(pair)
    h, w = pair.hosted, pair.website
    log, initial, _ = w("schedule", "pending")
    [post] = log["posts"]
    key = post[0]
    assert post == [key, keys[0], 7000, "EUR"]
    assert key in log["accepted"]
    assert initial[:3] == ["acknowledged", 1, 1]
    if outcome == "review":
        w("cancel")
        assert w("source") is None
    again, settled, _ = w("schedule", "settle", False)
    assert again["posts"] == [post]
    assert again["accepted"][key]["state"] == "paid"
    if outcome == "processed":
        assert settled == ["pending", 2, 1, "2028-03-28 23:00:00+00:00", 3]
        w("verify", key, keys[0])
        w("cancel")
        revision = 2
    else:
        # Step 07 requires manual review for a late receipt from a retired mandate.
        assert settled == initial
        revision = 1
    invoice = w("verify", key, keys[0], outcome)
    acknowledged = ["acknowledged", revision, revision, *settled[3:]]
    expected = [
        "external",
        settled[3],
        revision,
        {"all": keys, "recurring": keys[0]},
        2,
    ]
    assert w("reconcile") == acknowledged
    assert h("inspect_state", billing) == expected
    h("check_child", key)
    if outcome == "processed":
        pair.now += timedelta(days=29)
    assert h("sync", billing, True)["revision"] == revision
    for _ in range(2):
        history, current, _ = w("schedule")
        assert history["posts"] == [post]
        assert current == w("reconcile") == acknowledged
        assert w("verify", key, keys[0], outcome) == invoice
        assert h("inspect_state", billing) == expected


def test_snapshot_recovery(pair):
    billing, service, _ = transfer(pair)
    pair.workers["website"].stdin.close()
    assert pair.workers.pop("website").wait(timeout=10) == 0
    pair.hosted("outage", billing)
    pair.start("website")
    pair.connect()
    pair.website("renewal", billing, service)
    assert pair.hosted("sync", billing, True)["revision"] == 1
    assert pair.website("owners") == 1
    pair.hosted("revoke_owner", billing)
    assert pair.website("owners") == 0


def test_split_payers(pair):
    pair.hosted("split_payers")
    assert pair.website("disabled") == 2


@deployments
def test_compatibility_local(old, tmp_path):
    with ExitStack() as stack:
        pair = Pair(tmp_path, stack, old)
        billing, keys = pair.hosted("seed", "m", 1)
        key = pair.hosted("local_renewal", billing, keys)
        assert pair.website("disabled") == 3
        assert pair.website("legacy") == [[key, keys[0], 7000, "EUR"]]


def test_compatibility_reservation(tmp_path):
    with ExitStack() as stack:
        pair = Pair(tmp_path, stack, ("hosted", "website"))
        billing, service, keys = reserve(pair, days=1)
        evidence = pair.hosted("reservation_evidence", billing, keys)
        for side in ("website", "hosted"):
            pair.upgrade(side)
            assert pair.hosted("reservation_evidence", billing, keys) == evidence
            assert pair.website("disabled") == 2
            assert pair.website("legacy") == []
        pair.hosted("enable_checkout")
        assert (
            pair.hosted("checkout", "reserve", billing, service) == "already_reserved"
        )
        assert pair.hosted("sync", billing) is None
        assert pair.website("activate", billing, service)[:3] == ["acknowledged", 1, 1]
        assert pair.hosted("inspect_state", billing)[0] == "external"
