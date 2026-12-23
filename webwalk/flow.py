"""Flow discovery + the generic flow CLI — the seam that lets a flow live outside.

A **flow** teaches webwalk one site: its state signatures, rules, and (optionally)
its imperative extensions. The core stays flow-agnostic; a flow is loaded, not
baked in. There are two kinds:

  * **pure-data** — just a `flow.yaml` naming a `data/states.yaml`. No Python. The
    generic `where`/`run`/`graph` verbs work over it directly.
  * **code** — the manifest also names plugins (dotted paths): a server snapshot
    observer, a sub-flow factory, and extra CLI verbs. SCW is the worked example.

Discovery mirrors the sibling `knowledge-graph-editor` (convention over
registration), adapted for "data + optional code":

  * **entry points** — an installed flow package registers a `Flow` under the
    `webwalk.flows` entry-point group; `webwalk --flow <id>` finds it.
  * **path / manifest** — `--flow <dir>` (or `WEBWALK_FLOWS`, or a `flow.yaml` /
    `flows/*/flow.yaml` in the cwd) loads a flow straight from disk, no install.

The `Flow` *type* lives here in the core; `Flow` *instances* live in flow repos.
A flow repo's own thin CLI is just ``run_flow_cli(FLOW)``.

Manifest (`flow.yaml`)::

    id: scw
    description: Secure Code Warrior training
    api_hosts: [securecodewarrior.com]
    data:
      states:   data/states.yaml          # required
      missions: data/missions.yaml         # flow-specific extras, optional
      challenges: data/challenges.yaml
      coding_labs: data/coding-labs.yaml
    login:                                 # optional: how `login` hands off to a human
      url: https://example.com/login       # opened in a fresh tab the driver never drives
      ready_url: example.com/home          # a tab whose URL contains this is logged in
      ready_clear_of: entry                # optional, for a site whose sign-in form is at the
                                           # same address as the signed-in page: the tab must
                                           # also show no password field ("password") or no
                                           # field a credential or code goes into ("entry")
      wipe_profile: true                   # delete the browser profile first (default false);
                                           # keep_extensions: clear all site data but keep
                                           # installed extensions (a password manager's)
      token_hosts: [api.example.com]       # wait until these were seen carrying a bearer token
      op: true                             # offer to type 1Password credentials (asked at the
                                           # server's terminal); or {item: "<title or id>",
                                           # method: type | clipboard}  (clipboard: the human pastes)
    plugins:                               # omit entirely for a pure-data flow
      server:   webwalk.flows.scw.observers          # → WEBWALK_SERVER_PLUGINS
      subflows: webwalk.flows.scw.reader:build_subflows
      cli:      webwalk.flows.scw.reader:register_cli
"""

from __future__ import annotations

import importlib
import importlib.metadata
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from webwalk.cli._walk import execute_walk, load_course, make_callbacks
from webwalk.engine.matcher import match_states
from webwalk.graph import model_to_graph, states_to_graph, write_kge_graph

if TYPE_CHECKING:
    from webwalk.cli._walk import WalkCallbacks
    from webwalk.engine.subflow import SubFlow

ENTRY_POINT_GROUP = "webwalk.flows"
MANIFEST_NAME = "flow.yaml"

# A sub-flow factory: (flow, callbacks, window) -> the sub-flows a walk hands off
# to. Named by dotted path in the manifest's `plugins.subflows`.
SubFlowFactory = Callable[["Flow", "WalkCallbacks", str], "list[SubFlow]"]
# Extra CLI verbs a flow contributes (e.g. SCW's `mission`/`challenge`), named by
# `plugins.cli`. It mutates the Typer app in place.
CliRegister = Callable[[typer.Typer, "Flow"], None]


@dataclass
class Flow:
    """A resolved flow: its knowledge (data files) plus optional code plugins."""

    id: str
    description: str = ""
    data: dict[str, Path] = field(default_factory=dict)   # {"states": Path, "missions": Path, …}
    api_hosts: list[str] | None = None
    server_plugin: str = ""                                # dotted module path → WEBWALK_SERVER_PLUGINS
    subflow_factory: SubFlowFactory | None = None          # None → a plain page-state walk
    cli_register: CliRegister | None = None                # None → only the generic verbs
    root: Path | None = None                               # the flow directory (manifest location)
    login: dict[str, Any] | None = None                    # how a human logs in; see do_login

    @property
    def states_path(self) -> Path:
        """The required states file. Raises a friendly CLI error if it's missing."""
        p = self.data.get("states")
        if not p:
            typer.echo(f"Flow {self.id!r} declares no `data.states`.", err=True)
            raise typer.Exit(1)
        return p


def _import_attr(dotted: str) -> Any:
    """Import a ``module:attr`` (or ``module.attr``) reference to a callable/object."""
    if ":" in dotted:
        mod, _, attr = dotted.partition(":")
    else:
        mod, _, attr = dotted.rpartition(".")
    obj = importlib.import_module(mod)
    return getattr(obj, attr) if attr else obj


def load_flow(path: str | Path) -> Flow:
    """Load a flow from a `flow.yaml` manifest (or the directory containing one).

    Data paths resolve relative to the manifest; plugin dotted-paths are imported
    now (a pure-data flow with no `plugins:` imports nothing). The server plugin is
    kept as a string — the *server* process imports it, not the CLI.
    """
    import yaml

    p = Path(path)
    manifest = p / MANIFEST_NAME if p.is_dir() else p
    if not manifest.exists():
        typer.echo(f"No flow manifest at {manifest}", err=True)
        raise typer.Exit(1)
    doc = yaml.safe_load(manifest.read_text()) or {}
    root = manifest.parent

    data = {key: (root / rel).resolve() for key, rel in (doc.get("data") or {}).items()}
    plugins = doc.get("plugins") or {}
    subflows = plugins.get("subflows")
    cli = plugins.get("cli")

    return Flow(
        id=doc.get("id") or root.name,
        description=doc.get("description", ""),
        data=data,
        api_hosts=doc.get("api_hosts"),
        server_plugin=plugins.get("server", "") or "",
        subflow_factory=_import_attr(subflows) if subflows else None,
        cli_register=_import_attr(cli) if cli else None,
        root=root,
        login=doc.get("login"),
    )


def _scan_dir_for_flows(base: Path) -> dict[str, Flow]:
    """A flow.yaml directly in `base`, and any in `base/*/` (a `flows/` root)."""
    found: dict[str, Flow] = {}
    if (base / MANIFEST_NAME).exists():
        f = load_flow(base)
        found[f.id] = f
    for child in sorted(base.glob(f"*/{MANIFEST_NAME}")):
        f = load_flow(child)
        found.setdefault(f.id, f)
    return found


def discover() -> dict[str, Flow]:
    """All flows visible right now: installed (entry points) + on-disk (path scan).

    **Local wins.** A flow discovered on disk overrides an installed (entry-point)
    flow of the same id — so a knowledge repo's own `./flows/<id>/flow.yaml` takes
    precedence over a bundled flow webwalk happens to ship (e.g. a repo's local
    `scw` shadows webwalk's batteries-included `scw`). This is what keeps separate
    endeavors separate: the repo you're standing in expresses intent. Path roots
    come from `WEBWALK_FLOWS` (`:`/`,`-separated), then the current directory
    (`./flow.yaml` and `./flows/*/flow.yaml`); later roots override earlier ones.
    """
    flows: dict[str, Flow] = {}
    # Installed flows first (lowest precedence).
    for ep in importlib.metadata.entry_points(group=ENTRY_POINT_GROUP):
        try:
            obj = ep.load()
        except Exception:  # a broken/optional flow shouldn't sink discovery
            continue
        flow = obj() if callable(obj) and not isinstance(obj, type) else obj
        if isinstance(flow, Flow):
            flows[ep.name] = flow

    # On-disk flows override — local repo intent beats a globally-installed flow.
    roots: list[Path] = []
    raw = os.environ.get("WEBWALK_FLOWS", "")
    roots += [Path(r) for r in raw.replace(",", ":").split(":") if r.strip()]
    roots += [Path.cwd(), Path.cwd() / "flows"]
    for base in roots:
        if base.is_dir():
            for fid, flow in _scan_dir_for_flows(base).items():
                flows[fid] = flow
    return flows


def resolve(id_or_path: str) -> Flow:
    """Resolve a `--flow` value: a path to a manifest/dir, or a discovered flow id."""
    p = Path(id_or_path)
    if p.exists() or p.name == MANIFEST_NAME:
        return load_flow(p)
    flows = discover()
    if id_or_path in flows:
        return flows[id_or_path]
    known = ", ".join(sorted(flows)) or "(none)"
    typer.echo(f"Unknown flow {id_or_path!r}. Known: {known}. Or pass a path to a {MANIFEST_NAME}.", err=True)
    raise typer.Exit(1)


# --- the generic flow verbs (shared by a flow CLI and the bare `webwalk --flow`) ---


def _load_states(flow: Flow) -> list[dict[str, Any]]:
    import yaml

    path = flow.states_path
    if not path.exists():
        typer.echo(f"States file not found: {path}", err=True)
        raise typer.Exit(1)
    return (yaml.safe_load(path.read_text()) or {}).get("states", [])


def do_where(flow: Flow, window: str = "") -> None:
    """Observe the browser and report which of the flow's known state(s) match."""
    from webwalk.cli._shared import _call

    state_defs = _load_states(flow)
    result = _call("/observe", json={"label": "where", "window": window or None})
    payload = (result.get("record") or {}).get("state") or {}
    matched = match_states(state_defs, payload)
    typer.echo(json.dumps(
        {"matched": matched, "unambiguous": len(matched) == 1,
         "url": payload.get("url"), "title": payload.get("title")},
        indent=2, default=str,
    ))
    if not matched:
        raise typer.Exit(1)


def do_run(flow: Flow, *, to: str = "", window: str = "", once: bool = False,
           yes: bool = False, brief: bool = False) -> None:
    """Walk the flow's state graph: observe → match → act → verify, resumable."""
    state_defs, rule_defs, api_hosts = load_course(str(flow.states_path))
    if flow.api_hosts:
        api_hosts = flow.api_hosts
    cb = make_callbacks(window)
    subflows = flow.subflow_factory(flow, cb, window) if flow.subflow_factory else []
    execute_walk(
        state_defs, rule_defs, api_hosts, subflows=subflows,
        callbacks=cb, to=to, once=once, yes=yes, brief=brief,
    )


def do_login(flow: Flow, timeout: float = 540.0, wipe: bool | None = None, manual: bool = False) -> None:
    """Hand a login to the human and block until they are in.

    Driven by the flow's `login:` block. Optionally wipes the browser profile,
    opens the login page in a fresh tab (the driver stays on its own), then polls
    until some tab reaches `ready_url`; at that point the server focuses that tab
    and turns telemetry on. Nothing is observed before then.
    """
    import time

    from webwalk.cli._shared import _call

    cfg = flow.login or {}
    if not cfg.get("url") or not cfg.get("ready_url"):
        typer.echo(f"Flow {flow.id!r} has no `login:` block with `url` and `ready_url`.", err=True)
        raise typer.Exit(1)
    do_wipe = cfg.get("wipe_profile", False) if wipe is None else wipe
    # 1Password first, browser second: the lookup is what makes 1Password ask the
    # human to authorize `op`, and a Chrome launching at that moment hides the dialog.
    op = cfg.get("op")
    opts = op if isinstance(op, dict) else {}
    use_op = False
    if op and not manual:
        typer.echo("Looking up the login in 1Password on the server (it may ask for authorization there)...", err=True)
        found = _call("/session/login/authorize", timeout=180.0, json={"url": cfg["url"], "item": opts.get("item")})
        typer.echo(f"1Password: {json.dumps(found)}", err=True)
        use_op = bool(found.get("matching_items"))

    begun = _call("/session/login/begin", json={"url": cfg["url"], "wipe": do_wipe})
    if begun.get("error"):
        typer.echo(json.dumps(begun, indent=2), err=True)
        raise typer.Exit(1)
    typer.echo(f"Login tab opened (profile wiped: {do_wipe}).", err=True)

    if use_op:
        typer.echo("Asking at the server's terminal whether to hand over the credentials...", err=True)
        filled = _call("/session/login/fill", timeout=300.0,
                       json={"item": opts.get("item"), "submit": bool(opts.get("submit", True)),
                             "method": opts.get("method", "type")})
        typer.echo(f"1Password: {json.dumps(filled)}", err=True)
    typer.echo("Waiting for the login to finish (a human can complete or do it by hand in that tab)...", err=True)

    body = {"ready_url": cfg["ready_url"], "token_hosts": list(cfg.get("token_hosts") or []),
            "clear_of": cfg.get("ready_clear_of")}
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    announced = ""
    while time.monotonic() < deadline:
        time.sleep(3)
        last = _call("/session/login/poll", json=body)
        state = last.get("state", "")
        if state == "ready":
            typer.echo(json.dumps(last, indent=2))
            return
        if state != announced:
            announced = state
            if state == "waiting_for_token":
                typer.echo(
                    f"Logged in; waiting for the page to call {last.get('missing_token_hosts')}. "
                    "If this stalls, have the human click something that loads data.",
                    err=True,
                )
    if last.get("state") == "waiting_for_login":
        # Not logged in: show what the login page asked the site and how it answered.
        trace = _call("/session/login/trace", method="GET")
        last = {**last, "requests": [r for r in trace.get("requests", []) if r.get("method") != "GET"
                                     or r.get("type") == "Document"]}
    typer.echo(json.dumps({"timed_out": True, **last}, indent=2))
    raise typer.Exit(1)


def do_graph(flow: Flow, out: str = "") -> None:
    """Generate/refresh the flow's kge graph: the state layer (navigation) plus,
    if the flow ships a `data/model.yaml`, the data-model layer (endpoints +
    entities). Each layer clobbers only its own node/edge types, so they compose
    in one graph and neither disturbs the other (or any curated types)."""
    import yaml

    out_dir = out or f"./graphs/{flow.id}"
    # A scaffolded flow may have states but no rules yet — still graph the states.
    state_defs, rule_defs, _ = load_course(str(flow.states_path), require_rules=False)
    result = write_kge_graph(out_dir, states_to_graph(flow.id, state_defs, rule_defs))

    model_path = flow.data.get("model")
    if model_path and Path(model_path).exists():
        model = yaml.safe_load(Path(model_path).read_text()) or {}
        result = write_kge_graph(out_dir, model_to_graph(flow.id, model))

    typer.echo(json.dumps(result, indent=2, default=str))
    typer.echo(f"Serve it with:  kge serve   (from {Path(out_dir).parent})", err=True)


def bind_flow_commands(app: typer.Typer, flow: Flow) -> None:
    """Attach `where`/`run`/`graph` bound to a single, already-resolved flow."""

    @app.command()
    def where(window: Annotated[str, typer.Option(help="Observe this window (index/'latest'/url substring)")] = "") -> None:  # noqa: E501
        """Observe the browser and report which known flow state(s) you're in."""
        do_where(flow, window)

    @app.command()
    def run(
        to: Annotated[str, typer.Option(help="Walk until this state id (else until no rule applies)")] = "",
        window: Annotated[str, typer.Option(help="Observe/act on this window (index/'latest'/url substring)")] = "",
        once: Annotated[bool, typer.Option(help="Take a single step, then stop")] = False,
        yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't prompt before each step (autonomous)")] = False,
        brief: Annotated[bool, typer.Option("--brief", help="Compact text summary instead of full JSON")] = False,
    ) -> None:
        """Walk the flow's state graph: observe → match → act → verify, resumable."""
        do_run(flow, to=to, window=window, once=once, yes=yes, brief=brief)

    @app.command()
    def graph(
        out: Annotated[str, typer.Option(help="Output graph dir (default ./graphs/<flow>)")] = "",
    ) -> None:
        """Emit this flow's state graph as a kge knowledge graph (browse it in kge)."""
        do_graph(flow, out)

    @app.command()
    def login(
        timeout: Annotated[float, typer.Option(help="Seconds to wait for the human")] = 540.0,
        wipe: Annotated[bool | None, typer.Option("--wipe/--no-wipe", help="Override the flow's wipe_profile")] = None,
        manual: Annotated[bool, typer.Option("--manual", help="Skip 1Password; the human types")] = False,
    ) -> None:
        """Open the flow's login page for a human, wait until they're in, then attach."""
        do_login(flow, timeout, wipe, manual)


# Module-level so Typer's `get_type_hints` can resolve it inside the annotations
# below (under `from __future__ import annotations`, annotation strings are
# re-evaluated in module globals, not the enclosing function's locals).
_FLOW_OPT = typer.Option(..., "--flow", help=f"Flow id (installed) or path to a {MANIFEST_NAME}/dir")


def add_generic_flow_commands(app: typer.Typer) -> None:
    """Attach `where`/`run`/`graph` that take a `--flow <id|path>` (for bare `webwalk`)."""

    @app.command()
    def where(
        flow: Annotated[str, _FLOW_OPT],
        window: Annotated[str, typer.Option(help="Observe this window (index/'latest'/url substring)")] = "",
    ) -> None:
        """Observe the browser and report which known flow state(s) you're in."""
        do_where(resolve(flow), window)

    @app.command()
    def run(
        flow: Annotated[str, _FLOW_OPT],
        to: Annotated[str, typer.Option(help="Walk until this state id (else until no rule applies)")] = "",
        window: Annotated[str, typer.Option(help="Observe/act on this window (index/'latest'/url substring)")] = "",
        once: Annotated[bool, typer.Option(help="Take a single step, then stop")] = False,
        yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't prompt before each step (autonomous)")] = False,
        brief: Annotated[bool, typer.Option("--brief", help="Compact text summary instead of full JSON")] = False,
    ) -> None:
        """Walk a flow's state graph: observe → match → act → verify, resumable."""
        do_run(resolve(flow), to=to, window=window, once=once, yes=yes, brief=brief)

    @app.command()
    def graph(
        flow: Annotated[str, _FLOW_OPT],
        out: Annotated[str, typer.Option(help="Output graph dir (default ./graphs/<flow>)")] = "",
    ) -> None:
        """Emit a flow's state graph as a kge knowledge graph (browse it in kge)."""
        do_graph(resolve(flow), out)

    @app.command()
    def login(
        flow: Annotated[str, _FLOW_OPT],
        timeout: Annotated[float, typer.Option(help="Seconds to wait for the human")] = 540.0,
        wipe: Annotated[bool | None, typer.Option("--wipe/--no-wipe", help="Override the flow's wipe_profile")] = None,
        manual: Annotated[bool, typer.Option("--manual", help="Skip 1Password; the human types")] = False,
    ) -> None:
        """Open a flow's login page for a human, wait until they're in, then attach."""
        do_login(resolve(flow), timeout, wipe, manual)


def run_flow_cli(flow: Flow) -> None:
    """Build and run a flow's CLI: the core browser verbs + the generic flow verbs
    + whatever extra verbs the flow's `plugins.cli` registers. A flow repo's own
    console-script entry point is just ``run_flow_cli(FLOW)``."""
    from webwalk.cli.core import build_app

    app = build_app(
        flow.description or f"{flow.id} — webwalk flow: browser verbs + a `run` walker.",
        server_plugins=flow.server_plugin,
    )
    bind_flow_commands(app, flow)
    if flow.cli_register:
        flow.cli_register(app, flow)
    app()
