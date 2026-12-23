"""A direct DevTools connection to one tab, beside the WebDriver session.

Used for the login tab, which the driver deliberately never drives: commands
sent here (read the DOM, focus a field, insert text, press a key) run no script
in the page and leave none of the driver's markers behind.
"""

from __future__ import annotations

import contextlib
import json
import random
import time
from typing import Any


class CDPError(RuntimeError):
    """The browser rejected a DevTools command."""


class TabCDP:
    def __init__(self, debugger_address: str, target_id: str, timeout: float = 10.0) -> None:
        import websocket  # websocket-client, a selenium dependency

        # No Origin header: Chrome refuses DevTools sockets that send one it wasn't told to allow.
        self._ws = websocket.create_connection(
            f"ws://{debugger_address}/devtools/page/{target_id}", timeout=timeout, suppress_origin=True
        )
        self._next = 0

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._next += 1
        mid = self._next
        self._ws.send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(self._ws.recv())
            if msg.get("id") != mid:
                continue  # an event, or a reply to nothing we sent
            if "error" in msg:
                raise CDPError(f"{method}: {msg['error'].get('message')}")
            return msg.get("result") or {}

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._ws.close()

    def __enter__(self) -> TabCDP:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


# --- form fields, read without running script in the page ---

_SHOWN_ATTRS = ("type", "name", "id", "autocomplete", "placeholder", "aria-label")
_TEXT_TYPES = {None, "", "text", "email", "tel"}
_USER_WORDS = ("user", "login", "email", "member", "account")


def find_inputs(cdp: TabCDP) -> list[dict[str, Any]]:
    """Every <input> in the tab (through shadow roots and same-process frames), in
    document order: its DevTools node id, whether it is laid out, and a few
    identifying attributes. Never a value."""
    root = cdp.call("DOM.getDocument", {"depth": -1, "pierce": True})["root"]
    found: list[dict[str, Any]] = []

    def walk(node: dict[str, Any]) -> None:
        if node.get("nodeName") == "INPUT":
            flat = node.get("attributes") or []
            attrs = dict(zip(flat[::2], flat[1::2], strict=False))
            found.append({"node": node["nodeId"], **{k: attrs.get(k) for k in _SHOWN_ATTRS},
                          "readonly": "readonly" in attrs or "disabled" in attrs})
        for child in node.get("children") or []:
            walk(child)
        for child in node.get("shadowRoots") or []:
            walk(child)
        if node.get("contentDocument"):
            walk(node["contentDocument"])

    walk(root)
    for item in found:
        try:
            cdp.call("DOM.getBoxModel", {"nodeId": item["node"]})
            item["visible"] = True
        except CDPError:
            item["visible"] = False  # display:none and friends have no box
    return found


# What `ready_clear_of` in a flow's login block may name, and the input types each covers.
CLEAR_OF = {
    "password": {"password"},
    # anything a credential or a one-time code could be typed into
    "entry": {"password", None, "text", "email", "tel", "number", "search"},
}


def has_entry_fields(inputs: list[dict[str, Any]], kind: str) -> bool:
    """Is a visible, editable input of the kind named still on the page?"""
    types = CLEAR_OF[kind]
    for i in inputs:
        kind_of = (i.get("type") or "").lower() or None  # an <input> with no type is a text field
        if i["visible"] and not i["readonly"] and kind_of in types:
            return True
    return False


def pick_login_fields(inputs: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(username field, password field) among the visible inputs; either may be None."""
    usable = [i for i in inputs if i["visible"] and not i["readonly"]]
    password = next((i for i in usable if i.get("type") == "password"), None)
    texts = [i for i in usable if i.get("type") in _TEXT_TYPES]
    if password is not None:  # only fields that come before the password count
        texts = [i for i in texts if inputs.index(i) < inputs.index(password)]

    def looks_like_user(i: dict[str, Any]) -> bool:
        if "username" in (i.get("autocomplete") or ""):
            return True
        hay = " ".join(str(i.get(k) or "") for k in ("name", "id", "placeholder", "aria-label")).lower()
        return any(w in hay for w in _USER_WORDS)

    named = [i for i in texts if looks_like_user(i)]
    username = named[-1] if named else (texts[-1] if texts else None)
    return username, password


# --- typing the way a keyboard does ---
#
# `Input.insertText` drops a whole string into a field with no key events at
# all, and a site that watches how a login form is filled can tell. So fields
# are clicked with the mouse and typed one key at a time, each with its own
# key-down and key-up, at a person's pace.

_SHIFTED = dict(zip('!@#$%^&*()_+{}|:"<>?~', "1234567890-=[]\\;',./`", strict=True))
_PUNCT = {"-": ("Minus", 189), "=": ("Equal", 187), "[": ("BracketLeft", 219), "]": ("BracketRight", 221),
          "\\": ("Backslash", 220), ";": ("Semicolon", 186), "'": ("Quote", 222), ",": ("Comma", 188),
          ".": ("Period", 190), "/": ("Slash", 191), "`": ("Backquote", 192), " ": ("Space", 32)}


def _key_for(ch: str) -> tuple[str, int, bool]:
    """(DOM `code`, virtual key code, needs shift) for a character on a US keyboard."""
    shift = ch in _SHIFTED or ch.isupper()
    base = _SHIFTED.get(ch, ch).lower()
    if base.isascii() and base.isalpha():
        return f"Key{base.upper()}", ord(base.upper()), shift
    if base.isascii() and base.isdigit():
        return f"Digit{base}", ord(base), shift
    code, vk = _PUNCT.get(base, ("", 0))
    return code, vk, shift


def _pause(low: float, high: float) -> None:
    time.sleep(random.uniform(low, high))


def click_node(cdp: TabCDP, node_id: int) -> None:
    """Move the mouse to a field and click it."""
    with contextlib.suppress(CDPError):
        cdp.call("DOM.scrollIntoViewIfNeeded", {"nodeId": node_id})
    quad = cdp.call("DOM.getBoxModel", {"nodeId": node_id})["model"]["content"]
    xs, ys = quad[0::2], quad[1::2]
    x = min(xs) + (max(xs) - min(xs)) * random.uniform(0.25, 0.75)
    y = min(ys) + (max(ys) - min(ys)) * random.uniform(0.35, 0.65)
    start_x, start_y = x + random.uniform(-180, 180), y + random.uniform(60, 160)
    for step in range(1, 9):  # glide in rather than teleport
        t = step / 8
        cdp.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": start_x + (x - start_x) * t,
                                               "y": start_y + (y - start_y) * t})
        _pause(0.01, 0.03)
    click = {"x": x, "y": y, "button": "left", "clickCount": 1}
    cdp.call("Input.dispatchMouseEvent", {"type": "mousePressed", **click})
    _pause(0.05, 0.12)
    cdp.call("Input.dispatchMouseEvent", {"type": "mouseReleased", **click})


def type_text(cdp: TabCDP, node_id: int, text: str) -> None:
    """Click a field, then type `text` into it key by key."""
    click_node(cdp, node_id)
    cdp.call("DOM.focus", {"nodeId": node_id})  # in case the click landed on a label or overlay
    _pause(0.25, 0.6)
    shift_key = {"key": "Shift", "code": "ShiftLeft", "windowsVirtualKeyCode": 16, "nativeVirtualKeyCode": 16}
    for ch in text:
        code, vk, shift = _key_for(ch)
        key = {"key": ch, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk,
               "modifiers": 8 if shift else 0}
        if shift:
            cdp.call("Input.dispatchKeyEvent", {"type": "rawKeyDown", "modifiers": 8, **shift_key})
        cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": ch, "unmodifiedText": ch, **key})
        _pause(0.03, 0.09)
        cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **key})
        if shift:
            cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **shift_key})
        _pause(0.05, 0.19)


def press_enter(cdp: TabCDP) -> None:
    _pause(0.4, 0.9)
    key = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
    cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": "\r", **key})
    _pause(0.04, 0.1)
    cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **key})
