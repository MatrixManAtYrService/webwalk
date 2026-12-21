"""The login trace outlines requests without anything that could carry a secret."""

from __future__ import annotations

import json

from webwalk.server.session import BrowserSession


def _sent(rid: str, method: str, url: str, kind: str = "XHR", **extra: object) -> dict:
    request = {"url": url, "method": method, "headers": {"Authorization": "Bearer tok"}, "postData": "pw=hunter2"}
    params = {"requestId": rid, "type": kind, "request": request, **extra}
    return {"method": "Network.requestWillBeSent", "params": params}


def _got(rid: str, status: int) -> dict:
    return {"method": "Network.responseReceived", "params": {"requestId": rid, "response": {"status": status}}}


def test_outline_keeps_shape_and_drops_secrets() -> None:
    out = BrowserSession._outline_requests([
        _sent("1", "POST", "https://bank.test/api/login?session=abc"),
        _got("1", 403),
        _sent("2", "GET", "https://cdn.test/app.js", kind="Script"),
        _sent("3", "POST", "https://bank.test/auth", kind="Document"),
        _sent("3", "GET", "https://bank.test/home", kind="Document", redirectResponse={"status": 303}),
        _got("3", 200),
    ])
    assert [(r["method"], r["host"], r["path"], r["status"]) for r in out] == [
        ("POST", "bank.test", "/api/login", 403),
        ("POST", "bank.test", "/auth", 303),
        ("GET", "bank.test", "/home", 200),
    ]
    dumped = json.dumps(out)
    assert "hunter2" not in dumped and "tok" not in dumped and "abc" not in dumped
