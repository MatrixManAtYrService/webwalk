"""Credential fill: which 1Password items may be used where, which fields get
typed into, and that the browser is closed to clients while a login is open."""

from __future__ import annotations

import asyncio

import pytest

from webwalk.server.cdp import pick_login_fields
from webwalk.server.session import BrowserSession, LoginInProgress
from webwalk.server.vault import host_matches


def test_item_website_must_cover_the_tab_host() -> None:
    assert host_matches("bank.example.com", "https://bank.example.com/login")
    assert host_matches("bank.example.com", "example.com")
    assert host_matches("www.example.com", "https://example.com")
    assert not host_matches("example.com.evil.test", "https://example.com")
    assert not host_matches("notexample.com", "https://example.com")
    assert not host_matches("example.com", "https://bank.example.com")
    assert not host_matches("bank.example.com", "com")
    assert not host_matches("bank.example.com", "")


def _inp(**kw: object) -> dict:
    base = {"node": 0, "type": None, "name": None, "id": None, "autocomplete": None, "placeholder": None,
            "aria-label": None, "readonly": False, "visible": True}
    return {**base, **kw}


def test_picks_username_before_password_and_skips_hidden() -> None:
    search = _inp(node=1, name="q", placeholder="Search")
    hidden = _inp(node=2, type="password", visible=False)
    user = _inp(node=3, type="text", id="member")
    pw = _inp(node=4, type="password")
    after = _inp(node=5, type="text", name="promo")
    assert pick_login_fields([search, hidden, user, pw, after]) == (user, pw)


def test_username_only_page_and_empty_page() -> None:
    user = _inp(node=1, autocomplete="username")
    assert pick_login_fields([_inp(node=0, name="q"), user]) == (user, None)
    assert pick_login_fields([_inp(type="checkbox")]) == (None, None)


def test_browser_verbs_are_refused_during_a_login() -> None:
    s = BrowserSession()
    s._login = {"target": "t", "url": "https://example.com/login"}
    for call in (s.snapshot, s.windows, s.get_cookies, s.network_events, lambda: s.eval_js("return 1"),
                 lambda: s.connect("about:blank")):
        with pytest.raises(LoginInProgress):
            asyncio.run(call())
