"""Credentials from 1Password, used server-side with a human's say-so.

Nothing here returns a secret to an HTTP client. The server looks up Login
items whose own website matches the tab being logged in to (so a flow cannot
aim a credential at another site), asks the person at the server's terminal,
and only then reads the username and password to type them into that tab.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, TextIO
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


class NoTerminal(VaultError):
    """The server has nowhere to ask its human."""


def _console() -> tuple[TextIO, TextIO, bool]:
    """(reader, writer, close_after) for talking to the person who started the server.

    The controlling terminal if there is one. Otherwise the server's own stdin
    and stderr, which is what a server started over `ssh host cmd` (no terminal
    allocated) has; whoever started it is on the other end of those.
    """
    try:
        # Two handles: a single read+write text handle needs a seekable file, and
        # a terminal isn't always reported as one.
        return open("/dev/tty"), open("/dev/tty", "w"), True  # noqa: SIM115
    except OSError as exc:
        why = f"{type(exc).__name__}: {exc}"
    stdin = sys.stdin
    try:
        mode = os.fstat(stdin.fileno()).st_mode if stdin and not stdin.closed else 0
    except (OSError, ValueError):
        mode = 0
    if stdin is not None and (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stdin.isatty()):
        return stdin, sys.stderr, False
    raise NoTerminal(f"the server has no terminal or usable stdin to ask for approval at (/dev/tty: {why})")


def _read_line(reader: TextIO, deadline: float, pending: bytearray) -> str | None:
    """One line from the person at the server, or None once `deadline` passes.

    Read straight from the descriptor, not through the text handle: its buffer
    would hide lines from `select` and the wait would outlast the deadline.
    """
    import select

    fd = reader.fileno()
    while b"\n" not in pending:
        left = deadline - time.monotonic()
        if left <= 0 or not select.select([fd], [], [], left)[0]:
            return None
        chunk = os.read(fd, 1024)
        if not chunk:
            raise NoTerminal("the server's input is closed, so nobody can answer the approval question")
        pending += chunk
    line, _, rest = bytes(pending).partition(b"\n")
    pending[:] = rest
    return line.decode(errors="replace")


# One question at a time: a second asker waits its turn instead of printing over the first.
_asking = threading.Lock()


def ask_terminal(lines: list[str], question: str, valid: set[str], wait_s: float = 180.0) -> str | None:
    """Show `lines` and ask `question` of the person at the server until the
    answer (lowercased) is one of `valid`.

    Keys pressed before the question appeared are thrown away (on a terminal), so
    a stray Enter can't answer it. The question expires `wait_s` after it was
    shown: the terminal says so and None is returned, so an unanswered question
    never lingers to swallow whatever is typed next. Also None after three
    unusable answers. `valid` may contain "" to accept a bare Enter.
    """
    import termios

    with _asking:
        reader, writer, close_after = _console()
        try:
            deadline = time.monotonic() + wait_s
            pending = bytearray()  # typed but not yet taken as an answer, within this one question
            writer.write("\n" + "\n".join(lines) + "\n")
            for _ in range(3):
                writer.write(f"{question} ")
                writer.flush()
                with contextlib.suppress(termios.error, OSError, ValueError):
                    termios.tcflush(reader.fileno(), termios.TCIFLUSH)
                line = _read_line(reader, deadline, pending)
                if line is None:
                    with contextlib.suppress(termios.error, OSError, ValueError):
                        termios.tcflush(reader.fileno(), termios.TCIFLUSH)  # drop a half-typed answer
                    writer.write(
                        f"\n(no answer within {wait_s:.0f} seconds; this question has expired and counts as no)\n"
                    )
                    return None
                answer = line.strip().lower()
                if answer in valid:
                    return answer
                writer.write(f"  please answer one of: {', '.join(sorted(v or 'Enter' for v in valid))}\n")
            writer.write("(no usable answer; taken as no)\n")
            return None
        finally:
            writer.flush()
            if close_after:
                reader.close()
                writer.close()


def tell_terminal(lines: list[str]) -> None:
    """Print a notice to the person at the server, if there is a way to."""
    try:
        reader, writer, close_after = _console()
    except NoTerminal:
        return
    writer.write("\n" + "\n".join(lines) + "\n")
    writer.flush()
    if close_after:
        reader.close()
        writer.close()


TYPE_QUESTION = "Type the username and password into that tab and submit?"
CLIPBOARD_QUESTION = "Put the username, then the password, on this machine's clipboard for you to paste?"


def choose_item(tab_url: str, items: list[dict[str, Any]], question: str = TYPE_QUESTION) -> dict[str, Any] | None:
    """Ask the person at the terminal whether (and with which item) to log in."""
    host = urlparse(tab_url).netloc
    head = ["== login request ==", f"  tab:        {host}   ({tab_url.split('?')[0]})"]
    if len(items) == 1:
        it = items[0]
        head.append(f"  1Password:  \"{it['title']}\" (vault {it['vault']})")
        answer = ask_terminal(head, f"{question} [y/n]", {"y", "yes", "n", "no"})
        return it if answer in ("y", "yes") else None
    head.append(f"  1Password has {len(items)} logins for this site:")
    head += [f"    [{n}] \"{it['title']}\" (vault {it['vault']})" for n, it in enumerate(items, 1)]
    numbers = {str(n) for n in range(1, len(items) + 1)}
    head.append(f"  {question}")
    answer = ask_terminal(head, f"With which one? [1-{len(items)}, or n]", numbers | {"n", "no"})
    return items[int(answer) - 1] if answer in numbers else None


# --- clipboard handoff ---
#
# For sites that refuse synthetic input: the human pastes. The value reaches the
# clipboard tool on stdin (never on a command line), and is cleared afterwards
# only if the clipboard still holds it, so something the person copied since is
# left alone.


def clipboard_available() -> bool:
    return shutil.which("pbcopy") is not None and shutil.which("pbpaste") is not None


def clipboard_set(text: str) -> str:
    """Put `text` on the clipboard. Returns a digest to hand to `clipboard_clear`."""
    try:
        subprocess.run(["pbcopy"], input=text, text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise VaultError(f"could not write to the clipboard: {type(exc).__name__}") from exc
    return hashlib.sha256(text.encode()).hexdigest()


def clipboard_clear(digest: str) -> bool:
    """Empty the clipboard if it still holds the value `digest` was made from."""
    try:
        now = subprocess.run(["pbpaste"], capture_output=True, text=True, timeout=10).stdout
        if hashlib.sha256(now.encode()).hexdigest() != digest:
            return False
        subprocess.run(["pbcopy"], input="", text=True, check=True, timeout=10)
        return True
    except (OSError, subprocess.SubprocessError):
        return False
