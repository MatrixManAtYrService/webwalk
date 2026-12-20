"""The session remembers the bearer token a page sends, per host, server-side."""

from __future__ import annotations

from webwalk.server.session import BrowserSession


def _sent(url: str, headers: dict[str, str]) -> dict:
    return {"method": "Network.requestWillBeSent", "params": {"request": {"url": url, "headers": headers}}}


def test_remembers_latest_bearer_per_host() -> None:
    s = BrowserSession()
    s._remember_bearers([
        _sent("https://api.example.com/a", {"Authorization": "Bearer one"}),
        _sent("https://api.example.com/b", {"authorization": "Bearer two"}),
        _sent("https://other.example.com/c", {"Authorization": "Bearer three"}),
    ])
    assert s._bearers == {"api.example.com": "Bearer two", "other.example.com": "Bearer three"}


def test_ignores_other_schemes_events_and_missing_headers() -> None:
    s = BrowserSession()
    s._remember_bearers([
        _sent("https://api.example.com/a", {"Authorization": "Basic abc"}),
        _sent("https://api.example.com/a", {"Accept": "*/*"}),
        {"method": "Network.responseReceived", "params": {"response": {"headers": {"Authorization": "Bearer x"}}}},
        {"method": "Network.requestWillBeSent", "params": {}},
    ])
    assert s._bearers == {}
