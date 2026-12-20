"""A flow's `login:` block is loaded, and `login` refuses a flow without one."""

from __future__ import annotations

from pathlib import Path

import pytest
import typer

from webwalk.flow import do_login, load_flow


def _flow(tmp_path: Path, extra: str) -> Path:
    (tmp_path / "flow.yaml").write_text("id: demo\ndata:\n  states: data/states.yaml\n" + extra)
    return tmp_path


def test_login_block_is_loaded(tmp_path: Path) -> None:
    block = "login:\n  url: https://x.test/login\n  ready_url: x.test/home\n  wipe_profile: true\n"
    flow = load_flow(_flow(tmp_path, block))
    assert flow.login == {"url": "https://x.test/login", "ready_url": "x.test/home", "wipe_profile": True}


def test_login_refuses_flow_without_block(tmp_path: Path) -> None:
    flow = load_flow(_flow(tmp_path, ""))
    assert flow.login is None
    with pytest.raises(typer.Exit):
        do_login(flow)
