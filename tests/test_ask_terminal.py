"""A question at the server's terminal expires on its own, so it can't linger
and swallow whatever is typed next."""

from __future__ import annotations

import io
import os
import threading
import time

import pytest

from webwalk.server import vault


@pytest.fixture
def console(monkeypatch: pytest.MonkeyPatch):
    r, w = os.pipe()
    reader = os.fdopen(r, "r")
    out = io.StringIO()
    monkeypatch.setattr(vault, "_console", lambda: (reader, out, False))
    yield w, out
    reader.close()
    os.close(w)


def test_an_answer_in_time_is_returned(console) -> None:
    w, out = console
    os.write(w, b"Yes\n")
    assert vault.ask_terminal(["about to do a thing"], "ok?", {"yes", "no"}, wait_s=2) == "yes"
    assert "about to do a thing" in out.getvalue()


def test_no_answer_expires_and_says_so(console) -> None:
    _w, out = console
    started = time.monotonic()
    assert vault.ask_terminal(["x"], "ok?", {"yes", "no"}, wait_s=0.4) is None
    assert 0.3 < time.monotonic() - started < 2
    assert "expired" in out.getvalue()


def test_a_late_answer_does_not_reach_the_expired_question(console) -> None:
    w, _out = console
    assert vault.ask_terminal(["first"], "ok?", {"yes", "no"}, wait_s=0.3) is None
    os.write(w, b"yes\n")  # typed after the first question expired: it answers the next one
    assert vault.ask_terminal(["second"], "ok?", {"yes", "no"}, wait_s=2) == "yes"


def test_unusable_answers_do_not_extend_the_deadline(console) -> None:
    w, out = console
    os.write(w, b"maybe\n")
    started = time.monotonic()
    assert vault.ask_terminal(["x"], "ok?", {"yes", "no"}, wait_s=0.5) is None
    assert time.monotonic() - started < 2
    assert "please answer one of" in out.getvalue() and "expired" in out.getvalue()


def test_three_unusable_answers_is_a_no(console) -> None:
    w, out = console
    os.write(w, b"a\nb\nc\n")
    assert vault.ask_terminal(["x"], "ok?", {"yes", "no"}, wait_s=5) is None
    assert "no usable answer" in out.getvalue()


def test_questions_do_not_overlap(console) -> None:
    w, out = console
    got: list[str | None] = []
    t = threading.Thread(target=lambda: got.append(vault.ask_terminal(["one"], "first?", {"yes"}, wait_s=3)))
    t.start()
    time.sleep(0.2)
    u = threading.Thread(target=lambda: got.append(vault.ask_terminal(["two"], "second?", {"yes"}, wait_s=3)))
    u.start()
    time.sleep(0.2)
    assert "second?" not in out.getvalue()  # the second waits for the first to finish
    os.write(w, b"yes\n")
    t.join(3)
    time.sleep(0.2)
    assert "second?" in out.getvalue()
    os.write(w, b"yes\n")
    u.join(3)
    assert got == ["yes", "yes"]
