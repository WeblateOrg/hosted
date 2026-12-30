# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
"""Intercept only serialized ThePay requests. Keep the journal across restarts."""

import json
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

import requests
from django.conf import settings

journal = Path(settings.MEDIA_ROOT).parent / "provider.json"
lock = Lock()
send = requests.adapters.HTTPAdapter.send
mode = "paid"
fault = None


def history():
    return (
        json.loads(journal.read_text())
        if journal.exists()
        else {"posts": [], "lookups": [], "accepted": {}}
    )


def submit(log, path, body):
    uid = body["uid"]
    repeat = path.endswith("/savedauthorization")
    parent = path.split("/")[-2] if repeat else None
    if repeat:
        assert path == f"/v2/projects/123/payments/{parent}/savedauthorization"
        amount = int(body["value"]["amount"])
        currency = body["value"]["currency"]
    else:
        assert path == "/v1/projects/123/payments"
        amount = body["amount"]
        currency = body["currency_code"]
    log["posts"].append([uid, parent, amount, currency])
    if mode == "before":
        journal.write_text(json.dumps(log))
        raise requests.Timeout
    assert uid not in log["accepted"]
    state = {
        "reject": "error",
        "unavailable": "error",
        "pending": "waiting_for_confirmation",
        "after": "waiting_for_confirmation",
    }.get(mode, "paid")
    data = {
        "state": state,
        "currency": currency,
        "paid_amount": amount,
        "parent": {"recurring_payments_available": mode != "unavailable"},
    }
    log["accepted"][uid] = data
    if not repeat:
        data = {"pay_url": "https://provider.invalid/checkout"}
    return data


def transport(adapter, request, **kwargs):
    if request.url.startswith("https://api.cnb.cz/cnbapi/exrates/daily?"):
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"rates":[{"currencyCode":"EUR","rate":25.0}]}'
        return response
    if request.url == settings.HOSTED_ENTITLEMENTS_API:
        if fault == "offline":
            raise requests.ConnectionError
        response = send(adapter, request, **kwargs)
        if fault == "lost":
            assert response.status_code == 200
            raise requests.Timeout
        return response
    assert request.url.startswith("https://provider.invalid/")
    assert request.headers["Signature"]
    path = urlsplit(request.url).path
    response = requests.Response()
    response.status_code = 200
    with lock:
        log = history()
        if request.method == "POST":
            data = submit(log, path, json.loads(request.body))
        else:
            assert request.method == "GET"
            uid = path.split("/")[-1]
            assert path == f"/v1/projects/123/payments/{uid}"
            log["lookups"].append(uid)
            data = log["accepted"].get(uid, {})
            if not data:
                response.status_code = 404
        journal.write_text(json.dumps(log))
    if mode == "after" and request.method == "POST":
        raise requests.Timeout
    response._content = json.dumps(data).encode()
    return response


def settle():
    log = history()
    log["accepted"][log["posts"][-1][0]]["state"] = "paid"
    journal.write_text(json.dumps(log))


requests.adapters.HTTPAdapter.send = transport
