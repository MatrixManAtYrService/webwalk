"""`ready_clear_of`: a login at an address shared with the sign-in form is done
only when the form's fields are gone, and have stayed gone for two polls."""

from __future__ import annotations

from typing import Any

import pytest

from webwalk.server import session as session_mod
from webwalk.server.cdp import has_entry_fields
from webwalk.server.session import BrowserSession


def _inp(kind: str | None, visible: bool = True, readonly: bool = False) -> dict[str, Any]:
    return {"node": 1, "type": kind, "name": None, "id": None, "visible": visible, "readonly": readonly}


def test_password_kind_sees_only_password_fields() -> None:
    assert has_entry_fields([_inp("password")], "password")
    assert not has_entry_fields([_inp("text"), _inp(None)], "password")


def test_entry_kind_sees_code_and_text_fields() -> None:
    for kind in ("password", "text", None, "tel", "number", "email", "TEXT"):
        assert has_entry_fields([_inp(kind)], "entry"), kind
    assert not has_entry_fields([_inp("hidden"), _inp("checkbox"), _inp("submit")], "entry")


def test_hidden_and_readonly_fields_do_not_count() -> None:
    assert not has_entry_fields([_inp("password", visible=False), _inp("text", readonly=True)], "entry")


class _Driver:
    capabilities = {"goog:chromeOptions": {"debuggerAddress": "127.0.0.1:1"}}
    current_window_handle = "CDwindow-T1"
    window_handles = ["CDwindow-T1"]

    def execute_cdp_cmd(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert method == "Target.getTargets"
        return {"targetInfos": [{"type": "page", "targetId": "T1", "url": "https://x.test/_/"}]}


class _Tab:
    def __init__(self, *a: Any) -> None:
        pass

    def __enter__(self) -> "_Tab":
        return self

    def __exit__(self, *exc: object) -> None:
        pass


def _session(monkeypatch: pytest.MonkeyPatch, pages: list[Any]) -> BrowserSession:
    """A session whose login tab shows `pages` on successive polls (a list of inputs, or an error)."""
    it = iter(pages)

    def fake_inputs(cdp: Any) -> list[dict[str, Any]]:
        page = next(it)
        if isinstance(page, Exception):
            raise page
        return page

    monkeypatch.setattr(session_mod, "TabCDP", _Tab)
    monkeypatch.setattr(session_mod, "find_inputs", fake_inputs)
    s = BrowserSession()
    s._login = {"target": "T1", "url": "https://x.test/"}
    return s


def test_not_ready_while_the_sign_in_form_is_up(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _session(monkeypatch, [[_inp("text"), _inp("password")]] * 3)
    for _ in range(3):
        assert s._find_ready_tab_sync(_Driver(), "x.test/_/", "entry")["found"] is False


def test_ready_only_after_two_clear_polls(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _session(monkeypatch, [[_inp("password")], [], []])
    d = _Driver()
    assert s._find_ready_tab_sync(d, "x.test/_/", "entry")["found"] is False
    assert s._find_ready_tab_sync(d, "x.test/_/", "entry") == {"found": False, "tabs": 1, "waiting_on": "settling"}
    assert s._find_ready_tab_sync(d, "x.test/_/", "entry")["found"] is True


def test_a_code_page_after_a_blank_moment_resets_the_count(monkeypatch: pytest.MonkeyPatch) -> None:
    # password page -> blank between pages -> one-time-code page -> blank -> signed in, signed in
    s = _session(monkeypatch, [[_inp("password")], [], [_inp("text")], [], [], []])
    d = _Driver()
    got = [s._find_ready_tab_sync(d, "x.test/_/", "entry")["found"] for _ in range(5)]
    assert got == [False, False, False, False, True]


def test_a_tab_that_cannot_be_read_is_not_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _session(monkeypatch, [[], RuntimeError("navigating"), [], []])
    d = _Driver()
    got = [s._find_ready_tab_sync(d, "x.test/_/", "entry")["found"] for _ in range(4)]
    assert got == [False, False, False, True]


def test_without_clear_of_the_address_alone_decides(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _session(monkeypatch, [])
    assert s._find_ready_tab_sync(_Driver(), "x.test/_/")["found"] is True
