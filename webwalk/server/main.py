"""trainee-sim FastAPI server — owns the live Selenium session in memory.

Runs on the target machine (the one with the browser + training access). The
stateless CLI drives it over HTTP. Endpoints fall in three groups:
  - session lifecycle (connect / status / shutdown)
  - the telemetry gate (on / off)
  - observe / step (capture state, inject actions)
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import structlog
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from webwalk.server.config import SETTINGS
from webwalk.server.plugins import flow_router, load_server_plugins
from webwalk.server.session import SESSION, ActionFailed, LoginInProgress, NotConnected

logger = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    from webwalk.server.logging import setup_logging

    setup_logging()
    SETTINGS.ensure_dirs()
    logger.info("server_starting", data_dir=str(SETTINGS.data_dir), remote=bool(SETTINGS.webdriver_url))
    yield
    logger.info("server_stopping")
    await SESSION.shutdown()


app = FastAPI(
    title="webwalk-server",
    description="Drives a Selenium browser through training material via a live, server-resident session.",
    lifespan=lifespan,
)


@app.exception_handler(NotConnected)
async def _not_connected(request: Request, exc: NotConnected) -> JSONResponse:
    # 499 "action required": the CLI turns this into a "run connect first" hint.
    return JSONResponse(
        status_code=499,
        content={
            "error": "not_connected",
            "message": str(exc),
            "instructions": "Run `connect` to open the browser first.",
        },
    )


@app.exception_handler(LoginInProgress)
async def _login_in_progress(request: Request, exc: LoginInProgress) -> JSONResponse:
    return JSONResponse(status_code=423, content={"error": "login_in_progress", "message": str(exc)})


@app.exception_handler(HTTPException)
async def _http_exc(request: Request, exc: HTTPException) -> JSONResponse:
    content = exc.detail if isinstance(exc.detail, dict) else {"error": str(exc.detail)}
    return JSONResponse(status_code=exc.status_code, content=content)


# --- session lifecycle ---


class ConnectBody(BaseModel):
    start_url: str | None = None


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"status": "ok"}


@app.get("/session/status")
async def session_status() -> dict[str, Any]:
    return await SESSION.status()


@app.post("/session/connect")
async def session_connect(body: ConnectBody | None = None) -> dict[str, Any]:
    return await SESSION.connect(start_url=body.start_url if body else None)


@app.post("/session/shutdown")
async def session_shutdown() -> dict[str, Any]:
    await SESSION.shutdown()
    return {"status": "ok"}


# --- human login handoff ---


class LoginBeginBody(BaseModel):
    url: str
    wipe: bool | str = False  # true: delete the browser profile first; "keep_extensions": all but extensions


class LoginPollBody(BaseModel):
    ready_url: str  # a tab whose URL contains this is logged in
    token_hosts: list[str] = []  # hosts that must have been seen carrying a bearer token
    clear_of: str | None = None  # "password" or "entry": the tab must also show no such input


@app.post("/session/login/begin")
async def session_login_begin(body: LoginBeginBody) -> dict[str, Any]:
    try:
        return await SESSION.login_begin(body.url, wipe=body.wipe)
    except (ValueError, RuntimeError) as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


class LoginFillBody(BaseModel):
    item: str | None = None  # 1Password item title or id; default: whichever item's website matches the tab
    submit: bool = True
    method: str = "type"  # "type": the server types; "clipboard": the human pastes


class LoginAuthorizeBody(BaseModel):
    url: str
    item: str | None = None


@app.post("/session/login/authorize")
async def session_login_authorize(body: LoginAuthorizeBody) -> dict[str, Any]:
    return await SESSION.login_authorize(body.url, body.item)


@app.post("/session/login/fill")
async def session_login_fill(body: LoginFillBody | None = None) -> dict[str, Any]:
    body = body or LoginFillBody()
    try:
        return await SESSION.login_fill(item=body.item, submit=body.submit, method=body.method)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


@app.get("/session/login/fields")
async def session_login_fields() -> dict[str, Any]:
    try:
        return await SESSION.login_describe()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


@app.get("/session/login/trace")
async def session_login_trace() -> dict[str, Any]:
    try:
        return await SESSION.login_trace()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


@app.post("/session/login/cancel")
async def session_login_cancel() -> dict[str, Any]:
    try:
        return await SESSION.login_cancel()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


@app.post("/session/login/poll")
async def session_login_poll(body: LoginPollBody) -> dict[str, Any]:
    try:
        return await SESSION.login_poll(body.ready_url, body.token_hosts, body.clear_of)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


# --- windows / tabs ---


class SwitchBody(BaseModel):
    target: str  # index (0,1,…), 'latest'/'first', or a url/title substring


@app.get("/session/windows")
async def session_windows() -> dict[str, Any]:
    return await SESSION.windows()


@app.post("/session/switch")
async def session_switch(body: SwitchBody) -> dict[str, Any]:
    try:
        return await SESSION.switch(body.target)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


# --- telemetry gate ---


@app.post("/telemetry/{state}")
async def telemetry(state: str) -> dict[str, Any]:
    if state not in ("on", "off"):
        raise HTTPException(status_code=400, detail={"error": f"state must be 'on' or 'off', got {state!r}"})
    if state == "on" and SESSION.login_in_progress:
        raise LoginInProgress("A human login is in progress; telemetry turns on by itself when it finishes.")
    return await SESSION.set_telemetry(state == "on")


# --- observe / step ---


class ObserveBody(BaseModel):
    label: str = "observe"
    window: str | None = None


class StepBody(BaseModel):
    action: str  # click | type | navigate
    selector: str | None = None
    value: str | None = None
    label: str | None = None
    window: str | None = None
    by: str = "css"  # css | xpath
    secret: bool = False  # redact the value everywhere it is recorded
    frame: str | None = None  # nested-frame path, e.g. "0" or "0/1"
    settle: float = 0.0  # seconds to wait before the after-snapshot
    wait_after: str | None = None  # or: wait until this selector is visible first
    wait_after_timeout: float = 10.0
    enter: bool = False  # for `type`: press Enter after typing (submit the field)


class WaitBody(BaseModel):
    url: str | None = None
    element: str | None = None
    by: str = "css"
    timeout: float = 30.0
    window: str | None = None
    frame: str | None = None


@app.post("/observe")
async def observe(body: ObserveBody | None = None) -> dict[str, Any]:
    try:
        return await SESSION.observe(
            label=body.label if body else "observe",
            window=body.window if body else None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


@app.post("/step")
async def step(body: StepBody) -> dict[str, Any]:
    try:
        return await SESSION.act(
            action=body.action,
            selector=body.selector,
            value=body.value,
            label=body.label,
            window=body.window,
            by=body.by,
            secret=body.secret,
            frame=body.frame,
            settle=body.settle,
            wait_after=body.wait_after,
            wait_after_timeout=body.wait_after_timeout,
            enter=body.enter,
        )
    except ActionFailed as exc:
        raise HTTPException(status_code=422, detail={"error": "action_failed", "message": str(exc)})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


class FetchBody(BaseModel):
    url: str
    method: str = "GET"
    headers: dict[str, str] | None = None
    body: Any = None  # str sent as-is; anything else JSON-encoded
    timeout: float = 30.0
    page_auth: bool = False  # attach the SPA's own bearer token from web storage
    frame: str | None = None  # fire from inside this nested iframe's origin, e.g. "0/0"


@app.post("/fetch")
async def fetch(body: FetchBody) -> dict[str, Any]:
    """Fire a request from inside the logged-in page (carries its session).

    The training's own API, hit directly instead of via the UI — the rule
    runner's UI→API ratchet. Non-2xx responses come back normally (inspect
    `status`/`ok`); a thrown fetch surfaces as `ok:false, status:0, error`.
    """
    try:
        return await SESSION.fetch_in_page(
            url=body.url,
            method=body.method,
            headers=body.headers,
            body=body.body,
            timeout=body.timeout,
            page_auth=body.page_auth,
            frame=body.frame,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


@app.get("/cookies")
async def cookies() -> dict[str, Any]:
    """Return the live browser's cookies (incl. HttpOnly).

    For out-of-band, server-side downloads: an in-page `fetch` of a file link is
    CORS-blocked when the LMS redirects to a cross-origin signed-storage host, so
    a caller replays the download from the server with these cookies instead.
    """
    return {"cookies": await SESSION.get_cookies()}


class EvalBody(BaseModel):
    script: str
    args: list[Any] | None = None
    frame: str | None = None  # run inside a nested iframe, e.g. "0" or "0/1"


@app.post("/eval")
async def eval_endpoint(body: EvalBody) -> dict[str, Any]:
    """Run JS in the page and return its JSON-able result (introspection)."""
    try:
        return await SESSION.eval_js(script=body.script, args=body.args, frame=body.frame)
    except ActionFailed as exc:
        raise HTTPException(status_code=422, detail={"error": "action_failed", "message": str(exc)})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


@app.get("/network")
async def network(since: float | None = None) -> dict[str, Any]:
    """Debug view of the network recorder: state + currently buffered events.

    Pumps the recorder and returns a non-destructive peek, so you can inspect
    the training's API traffic without taking a full observe/step. `since`
    (seconds) trims to just the last N seconds. Empty while telemetry is off
    (nothing is retained during auth).
    """
    return await SESSION.network_events(since=since)


@app.post("/wait")
async def wait(body: WaitBody) -> dict[str, Any]:
    try:
        return await SESSION.wait_for(
            url=body.url,
            element=body.element,
            by=body.by,
            timeout=body.timeout,
            window=body.window,
            frame=body.frame,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"error": str(exc)})


# --- flow plugins ---
#
# Load any flow-selected server plugins (WEBWALK_SERVER_PLUGINS) so they can
# register snapshot extensions + routes, then mount their routes. Done at import
# time so it applies under both `serve` and uvicorn's `--reload` worker. A bare,
# flow-agnostic server loads nothing and mounts an empty router.
load_server_plugins()
app.include_router(flow_router)
