"""A direct DevTools connection to one tab, beside the WebDriver session.

Used for the login tab, which the driver deliberately never drives: commands
sent here (read the DOM, focus a field, insert text, press a key) run no script
in the page and leave none of the driver's markers behind.
"""

from __future__ import annotations

import contextlib
import json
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


def insert_text(cdp: TabCDP, node_id: int, text: str) -> None:
    cdp.call("DOM.focus", {"nodeId": node_id})
    cdp.call("Input.insertText", {"text": text})


def press_enter(cdp: TabCDP) -> None:
    key = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13}
    cdp.call("Input.dispatchKeyEvent", {"type": "keyDown", "text": "\r", **key})
    cdp.call("Input.dispatchKeyEvent", {"type": "keyUp", **key})
