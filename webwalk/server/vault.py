"""Credentials from 1Password, used server-side with a human's say-so.

Nothing here returns a secret to an HTTP client. The server looks up Login
items whose own website matches the tab being logged in to (so a flow cannot
aim a credential at another site), asks the person at the server's terminal,
and only then reads the username and password to type them into that tab.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from typing import Any
from urllib.parse import urlparse


class VaultError(RuntimeError):
    """1Password could not be used; the message is safe to show a client."""


def op_available() -> bool:
    return shutil.which("op") is not None


def _op(*args: str, timeout: float = 120.0) -> str:
    try:
        res = subprocess.run(["op", *args], capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as exc:
        raise VaultError("1Password did not answer in time (was its unlock prompt dismissed?)") from exc
    if res.returncode != 0:
        first = (res.stderr.strip().splitlines() or ["unknown error"])[0]
        raise VaultError(f"op {args[0]} failed: {first}")
    return res.stdout


def host_matches(tab_host: str, item_url: str) -> bool:
    """Does a 1Password item's website cover this tab's host? Same host, or the
    tab is a subdomain of it (an item for example.com covers bank.example.com)."""
    raw = item_url if "//" in item_url else f"https://{item_url}"
    item_host = (urlparse(raw).hostname or "").lower().removeprefix("www.")
    tab = tab_host.lower().split(":")[0].removeprefix("www.")
    return bool(item_host) and "." in item_host and (tab == item_host or tab.endswith("." + item_host))


def find_login_items(tab_host: str, wanted: str | None = None) -> list[dict[str, Any]]:
    """Login items whose website matches `tab_host` (and title/id `wanted`, if given)."""
    items = json.loads(_op("item", "list", "--categories", "Login", "--format", "json") or "[]")
    out: list[dict[str, Any]] = []
    for it in items:
        if not any(host_matches(tab_host, u.get("href") or "") for u in it.get("urls") or []):
            continue
        if wanted and wanted not in (it.get("id"), it.get("title")):
            continue
        vault = it.get("vault") or {}
        out.append({"id": it["id"], "title": it.get("title") or it["id"],
                    "vault_id": vault.get("id"), "vault": vault.get("name") or vault.get("id")})
    return out


def read_credentials(item: dict[str, Any]) -> tuple[str, str]:
    base = f"op://{item['vault_id']}/{item['id']}"
    return _op("read", "--no-newline", f"{base}/username"), _op("read", "--no-newline", f"{base}/password")


def ask_terminal(lines: list[str], question: str, wait_s: float = 180.0) -> str:
    """Show `lines` and ask `question` on the server's controlling terminal.

    Returns the stripped answer, or "" if there is no terminal or the answer came
    too late to still be meant.
    """
    try:
        tty = open("/dev/tty", "r+")  # noqa: SIM115
    except OSError:
        return ""
    with tty:
        asked = time.monotonic()
        tty.write("\n" + "\n".join(lines) + f"\n{question} ")
        tty.flush()
        answer = tty.readline().strip()
        if time.monotonic() - asked > wait_s:
            tty.write("(too late; ignored)\n")
            return ""
        return answer


def tell_terminal(lines: list[str]) -> None:
    """Print a notice on the server's controlling terminal, if it has one."""
    try:
        with open("/dev/tty", "w") as tty:
            tty.write("\n" + "\n".join(lines) + "\n")
    except OSError:
        pass


def choose_item(tab_url: str, items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Ask the person at the terminal whether (and with which item) to log in."""
    host = urlparse(tab_url).netloc
    head = ["== login request ==", f"  tab:        {host}   ({tab_url.split('?')[0]})"]
    if len(items) == 1:
        it = items[0]
        head.append(f"  1Password:  \"{it['title']}\" (vault {it['vault']})")
        answer = ask_terminal(head, "Type the username and password into that tab and submit? [y/N]")
        return it if answer.lower() in ("y", "yes") else None
    head += [f"  [{n}] \"{it['title']}\" (vault {it['vault']})" for n, it in enumerate(items, 1)]
    answer = ask_terminal(head, f"Log in with which 1Password item? [1-{len(items)}, or n]")
    return items[int(answer) - 1] if answer.isdigit() and 1 <= int(answer) <= len(items) else None
