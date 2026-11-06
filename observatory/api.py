"""
The Observatory API — GET only, bearer-token auth, no write path anywhere.

    GET /api/v1/health                 no auth: ok + projector lag
    GET /api/v1/state
    GET /api/v1/events?since_id=&ring=&severity=&limit=
    GET /api/v1/trades?days=&anchor=latest
    GET /api/v1/trace/signal/{id}
    GET /api/v1/candles?tf=&days=&anchor=latest
    GET /api/v1/perf?window=day|week|all&anchor=latest
                                       anchor=latest ends the window at the newest row
                                       (default: now); every answer has newest_data_at
    GET /api/v1/heartbeats?minutes=
    GET /api/v1/agents                 every agent, silent ones included (Task O2b)
    GET /api/v1/agents/{agent}/log?limit=&before_id=
    GET /api/v1/activity?agent=&level=&q=&since=&before_id=&limit=
    GET /api/v1/ws-ticket              a one-time ticket for /ws/events (Task O2c)
    WS  /ws/events?ticket=&since_id=   pushes new events
    GET /  and any other path          the static web app shell (no auth, no data)

Auth: `Authorization: Bearer <token>`, compared in constant time. The token
never travels in a URL. Browsers cannot set headers on a WebSocket handshake, so
the app first fetches a one-time ticket with its bearer header and puts THAT in
the WebSocket URL: used once or 30 s old, a leaked ticket is worthless. A
`token=` query parameter is refused with close code 4401. uvicorn logs every
handshake URL whatever its access log is set to, so a logging filter rewrites
token= and ticket= values to * as a second lock. Any method other than GET/HEAD
is answered 405 before routing. CORS is off. OpenAPI/docs pages are off.

Static web app (Task O3): observatory/static holds the committed Next.js build.
It is served for every path that is NOT under /api or /ws, without auth,
because it contains no data: the app asks for the token and every data call it
makes goes through the token-protected routes above. Resolution follows the
Next.js static-export convention (file, file.html, dir/index.html, else the
app's 404.html with status 404). A path under /api or /ws never falls through
to the shell. HTML is never cached; hashed assets are immutable; a Content
Security Policy keeps the page on this origin and forbids service workers.
HEAD on these paths answers what GET answers, without the body.

Run:  python -m observatory.api      (reads OBSERVATORY_* from the environment)
"""
import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Optional

import psycopg2
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path as PathParam, Query, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.websockets import WebSocketDisconnect

from . import queries
from .db import DatabaseUnavailable, ReadOnlyDB
from .events import SEVERITIES, Projector
from .settings import Settings, SettingsError, load_settings

logger = logging.getLogger("observatory.api")

_ALLOWED_METHODS = ("GET", "HEAD")
WS_PUSH_INTERVAL_S = 1.0
WS_BATCH_LIMIT = 200
WS_TICKET_TTL_S = 30
WS_TICKET_MAX_OUTSTANDING = 100
WS_CLOSE_UNAUTHORIZED = 4401
# Free-text parameters may not carry NUL: the database driver refuses it (422, not 500).
_NO_NUL = r"^[^\x00]*$"

STATIC_DIR = Path(__file__).resolve().parent / "static"
_RESERVED_PREFIXES = ("/api", "/ws")
_MEDIA_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".json": "application/json",
    ".webmanifest": "application/manifest+json",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".svg": "image/svg+xml",
    ".woff2": "font/woff2",
}
_STATIC_HEADERS = {
    # Everything the page may load or contact is on this origin; no service
    # worker may ever be registered (stale trading data must not look live).
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self'; connect-src 'self'; manifest-src 'self'; "
        "worker-src 'none'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class WsTickets:
    """
    One-time WebSocket tickets, in memory only: single use, short-lived, and a
    bounded number outstanding (the oldest is evicted). Only a hash of each is
    held, so neither memory nor the timing of a lookup says anything about one.
    """

    def __init__(self, ttl_s: float = WS_TICKET_TTL_S, max_outstanding: int = WS_TICKET_MAX_OUTSTANDING, clock=time.monotonic) -> None:
        self.ttl_s = ttl_s
        self.max_outstanding = max_outstanding
        self._clock = clock
        self._lock = threading.Lock()
        self._expiry: "OrderedDict[bytes, float]" = OrderedDict()  # issue order, so also expiry order

    @staticmethod
    def _key(ticket: str) -> bytes:
        return hashlib.sha256(ticket.encode("utf-8", "replace")).digest()

    def issue(self) -> str:
        ticket = secrets.token_urlsafe(32)
        with self._lock:
            now = self._clock()
            while self._expiry and next(iter(self._expiry.values())) <= now:
                self._expiry.popitem(last=False)
            while len(self._expiry) >= self.max_outstanding:
                self._expiry.popitem(last=False)
            self._expiry[self._key(ticket)] = now + self.ttl_s
        return ticket

    def redeem(self, ticket: Optional[str]) -> bool:
        """True once for a live ticket. Any attempt uses it up, valid or not."""
        if not ticket:
            return False
        with self._lock:
            expires = self._expiry.pop(self._key(ticket), None)
            return expires is not None and self._clock() < expires

    def outstanding(self) -> int:
        with self._lock:
            return len(self._expiry)


def _spelled(word: str) -> str:
    """Each letter as itself or percent-encoded: ?%74oken= reaches the app as token=."""
    return "".join(f"(?:{c}|%{ord(c):02x}|%{ord(c.upper()):02x})" for c in word)


# The value after token= or ticket=, up to the next parameter or space. A quote
# ends it only where a quote could close it (before &, a space or the end), so a
# quote inside a crafted value does not leave the rest of it in the clear.
_SECRET_VALUE = re.compile(
    r"(?i)((?:" + _spelled("token") + "|" + _spelled("ticket") + r")(?:=|%3d)[\"']?)[^&\s]+?(?=[\"']?(?:[&\s]|$))"
)
_BEARER_VALUE = re.compile(r"(?i)(bearer(?:\s|%20|\+)+)[^&\s\"']+")
_REDACTED_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi")


def redact_secrets(text: str) -> str:
    return _BEARER_VALUE.sub(r"\1*", _SECRET_VALUE.sub(r"\1*", text))


class RedactSecrets(logging.Filter):
    """
    Rewrites token= and ticket= values to * in a log record, whichever part of
    it they arrive in. A record with nothing to hide is left untouched, and the
    arguments keep their shape, because uvicorn's access formatter unpacks them.
    """

    @staticmethod
    def _clean(value: Any) -> Any:
        if isinstance(value, str):
            return redact_secrets(value)
        try:
            text = str(value)
        except Exception:
            return value
        cleaned = redact_secrets(text)
        return value if cleaned == text else cleaned

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            # A bad format string: logging would print the raw arguments to stderr.
            record.msg, record.args = redact_secrets(f"{record.msg} {record.args}"), None
            message = record.msg
        if redact_secrets(message) != message:
            if isinstance(record.args, tuple):
                record.args = tuple(self._clean(arg) for arg in record.args)
            elif isinstance(record.args, Mapping):
                record.args = {key: self._clean(arg) for key, arg in record.args.items()}
            record.msg = self._clean(record.msg)
            try:
                rebuilt = record.getMessage()
                still_there = redact_secrets(rebuilt) != rebuilt
            except Exception:
                still_there = True
            if still_there:  # e.g. "token=%s": the key is in the format, the value in the arguments
                record.__dict__.pop("color_message", None)
                record.msg, record.args = redact_secrets(message), None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_secrets(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_secrets(record.stack_info)
        return True


def install_log_redaction() -> None:
    """
    Put the filter on uvicorn's loggers and on every handler they or the root
    logger have. A filter on a logger only sees what is logged directly to it;
    one on a handler sees everything that reaches it. Safe to call repeatedly,
    and needed again after anything reconfigures logging.
    """
    named = [logging.getLogger(name) for name in _REDACTED_LOGGERS]
    root = logging.getLogger()
    targets = [*named, root]
    for source in (*named, root):
        targets.extend(source.handlers)
    for target in targets:
        if not any(isinstance(existing, RedactSecrets) for existing in target.filters):
            target.addFilter(RedactSecrets())


class ReadOnlyMethods:
    """ASGI middleware: every HTTP request that is not GET/HEAD gets 405."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["method"] not in _ALLOWED_METHODS:
            response = JSONResponse(
                {"error": "method not allowed: the observatory is read-only"},
                status_code=405,
                headers={"Allow": ", ".join(_ALLOWED_METHODS)},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _is_reserved(url_path: str) -> bool:
    return any(url_path == p or url_path.startswith(p + "/") for p in _RESERVED_PREFIXES)


def _resolve_static(root: Path, rel: str) -> Optional[Path]:
    """The file for a request path, or None. Never escapes `root`."""
    if "\x00" in rel:
        return None
    rel = rel.strip("/")
    candidates = ["index.html"] if not rel else [rel, f"{rel}.html", f"{rel}/index.html"]
    for candidate in candidates:
        path = (root / candidate).resolve()
        if path.is_file() and (path == root or root in path.parents):
            return path
    return None


def _static_response(root: Path, path: Path, status_code: int = 200) -> FileResponse:
    headers = dict(_STATIC_HEADERS)
    parts = path.relative_to(root).parts
    if parts[:2] == ("_next", "static"):
        headers["Cache-Control"] = "public, max-age=31536000, immutable"  # content-hashed names
    elif path.suffix in (".html", ".txt", ".webmanifest"):
        headers["Cache-Control"] = "no-store"
    else:
        headers["Cache-Control"] = "public, max-age=3600"
    return FileResponse(path, status_code=status_code, media_type=_MEDIA_TYPES.get(path.suffix), headers=headers)


def _token_matches(presented: Optional[str], expected: str) -> bool:
    if not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def _bearer(header: Optional[str]) -> Optional[str]:
    if not header:
        return None
    scheme, _, value = header.partition(" ")
    return value.strip() if scheme.lower() == "bearer" and value.strip() else None


def build_app(
    settings: Optional[Settings] = None,
    db: Optional[ReadOnlyDB] = None,
    projector: Optional[Projector] = None,
    start_projector: bool = True,
    clock=_utcnow,
    static_dir: Optional[Path] = None,
    tickets: Optional[WsTickets] = None,
) -> FastAPI:
    """Assemble the app. Raises SettingsError when the environment is incomplete."""
    install_log_redaction()
    settings = settings or load_settings()
    tickets = tickets or WsTickets()
    db = db or ReadOnlyDB(settings.database_url)
    projector = projector or Projector(db)
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        thread = None
        if start_projector:
            thread = threading.Thread(target=projector.run, args=(stop,), name="observatory-projector", daemon=True)
            thread.start()
        try:
            yield
        finally:
            stop.set()
            if thread is not None:
                thread.join(timeout=5)
            db.close()

    app = FastAPI(
        title="NEXUS Observatory",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(ReadOnlyMethods)
    app.state.projector = projector
    app.state.db = db
    app.state.ws_tickets = tickets

    def require_token(request: Request) -> None:
        if not _token_matches(_bearer(request.headers.get("authorization")), settings.token):
            raise HTTPException(status_code=401, detail="unauthorized", headers={"WWW-Authenticate": "Bearer"})

    @app.exception_handler(DatabaseUnavailable)
    async def _db_unavailable(_request: Request, exc: DatabaseUnavailable):
        logger.error("database unavailable: %s", exc)
        return JSONResponse({"error": "database unavailable"}, status_code=503)

    @app.exception_handler(psycopg2.Error)
    async def _db_error(_request: Request, exc: psycopg2.Error):
        # e.g. a query cancelled by the 5 s statement timeout. The class name is
        # logged; nothing from the database is echoed to the client.
        logger.error("database error: %s", type(exc).__name__)
        return JSONResponse({"error": "database error"}, status_code=503)

    @app.get("/api/v1/health")
    def health():
        projector_health = projector.health()
        return {"ok": True, "projector_lag_s": projector_health["lag_s"], "projector": projector_health}

    api = APIRouter(prefix="/api/v1", dependencies=[Depends(require_token)])

    @api.get("/ws-ticket")
    def ws_ticket():
        return JSONResponse(
            {"ticket": tickets.issue(), "expires_in": tickets.ttl_s},
            headers={"Cache-Control": "no-store"},
        )

    @api.get("/state")
    def state():
        return queries.state(db, clock())

    @api.get("/events")
    def events(
        since_id: int = Query(0, ge=0),
        ring: Optional[int] = Query(None, ge=0, le=3),
        severity: Optional[Literal[SEVERITIES]] = Query(None),
        limit: int = Query(100, ge=1, le=500),
    ):
        found = projector.events(since_id=since_id, ring=ring, severity=severity, limit=limit)
        return {
            "epoch": projector.epoch,
            "last_event_id": projector.last_event_id(),
            "count": len(found),
            "events": found,
        }

    @api.get("/trades")
    def trades(days: int = Query(7, ge=1, le=90), anchor: Optional[Literal[queries.ANCHORS]] = Query(None)):
        return queries.trades(db, clock(), days, anchor=anchor)

    @api.get("/trace/signal/{signal_id}")
    def trace_signal(signal_id: int):
        found = queries.trace_signal(db, signal_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"signal {signal_id} not found")
        return found

    @api.get("/candles")
    def candles(
        tf: Literal[queries.TIMEFRAMES] = Query("1h"),
        days: int = Query(7, ge=1, le=365),
        anchor: Optional[Literal[queries.ANCHORS]] = Query(None),
    ):
        return queries.candles(db, clock(), tf, days, anchor=anchor)

    @api.get("/perf")
    def perf(
        window: Literal[tuple(queries.WINDOWS)] = Query("all"),
        anchor: Optional[Literal[queries.ANCHORS]] = Query(None),
    ):
        return queries.perf(db, clock(), window, anchor=anchor)

    @api.get("/heartbeats")
    def heartbeats(minutes: int = Query(60, ge=1, le=1440)):
        return queries.heartbeats(db, clock(), minutes)

    app.include_router(api)
    app.state.api_router = api  # the token-protected routes, for audits and tests

    # Task O2b: the agent action log. Its own router, under the same token
    # dependency; app.state.api_routers lists every protected router.
    agents_api = APIRouter(prefix="/api/v1", dependencies=[Depends(require_token)])

    @agents_api.get("/agents")
    def agents():
        return queries.agents(db, clock())

    @agents_api.get("/agents/{agent}/log")
    def agent_log(
        agent: str = PathParam(..., min_length=1, max_length=64, pattern=_NO_NUL),
        limit: int = Query(100, ge=1, le=500),
        before_id: Optional[int] = Query(None, ge=1),
    ):
        found = queries.agent_log(db, clock(), agent, limit, before_id)
        if found is None:
            raise HTTPException(status_code=404, detail=f"unknown agent {agent!r}")
        return found

    @agents_api.get("/activity")
    def activity(
        agent: Optional[str] = Query(None, min_length=1, max_length=64, pattern=_NO_NUL),
        level: Optional[Literal[queries.LOG_LEVELS]] = Query(None),
        q: Optional[str] = Query(None, min_length=1, max_length=200, pattern=_NO_NUL),
        since: Optional[datetime] = Query(None),
        before_id: Optional[int] = Query(None, ge=1),
        limit: int = Query(100, ge=1, le=500),
    ):
        if since is not None and since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)  # every time in this API is UTC
        return queries.activity(db, clock(), agent=agent, level=level, q=q, since=since, before_id=before_id, limit=limit)

    app.include_router(agents_api)
    app.state.api_routers = [api, agents_api]

    async def _refuse(websocket: WebSocket) -> None:
        # Accepted first: closed during the handshake, a client only ever sees
        # a bare 403, never the close code.
        try:
            await websocket.accept()
            await websocket.close(code=WS_CLOSE_UNAUTHORIZED)
        except (WebSocketDisconnect, RuntimeError) as exc:
            logger.info("WebSocket client left while being refused: %s", type(exc).__name__)

    @app.websocket("/ws/events")
    async def ws_events(websocket: WebSocket):
        if "token" in websocket.query_params:
            # Refused even with a valid token or ticket beside it. Never accepted again.
            logger.warning("WebSocket refused: it carried the access token in its URL (value not logged)")
            await _refuse(websocket)
            return
        if not tickets.redeem(websocket.query_params.get("ticket")):
            logger.info("WebSocket refused: its ticket was missing, used or expired")
            await _refuse(websocket)
            return
        await websocket.accept()
        try:
            last = int(websocket.query_params.get("since_id") or projector.last_event_id())
        except ValueError:
            last = projector.last_event_id()
        try:
            while True:
                batch = projector.events(since_id=last, limit=WS_BATCH_LIMIT)
                for event in batch:
                    await websocket.send_json(event)
                    last = event["id"]
                try:
                    message = await asyncio.wait_for(websocket.receive(), timeout=WS_PUSH_INTERVAL_S)
                except asyncio.TimeoutError:
                    continue
                if message.get("type") == "websocket.disconnect":
                    return
        except WebSocketDisconnect:
            return

    # The web app shell. Registered LAST, so every API and WebSocket route is
    # matched first; and it refuses anything under /api or /ws outright, so an
    # unknown API path answers 404 JSON, never the shell.
    static_root = (static_dir or STATIC_DIR).resolve()

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def web_app(path: str, request: Request):
        head = request.method == "HEAD"
        if _is_reserved("/" + path):
            # HEAD is for the shell only: the API stays GET, as it always was.
            if head:
                return Response(status_code=405, headers={"Allow": "GET"})
            return JSONResponse({"error": "not found"}, status_code=404)
        found = _resolve_static(static_root, path)
        if found is not None:
            return _static_response(static_root, found)  # FileResponse omits the body on HEAD
        fallback = static_root / "404.html"
        if fallback.is_file():
            return _static_response(static_root, fallback, status_code=404)
        return Response(status_code=404) if head else JSONResponse({"error": "not found"}, status_code=404)

    return app


def _server_config(app: FastAPI, settings: Settings):
    import uvicorn

    config = uvicorn.Config(
        app,
        host=settings.bind,
        port=settings.port,
        access_log=False,  # no request is worth a log line; the redaction filter covers it if turned on
        server_header=False,
        proxy_headers=False,
        log_level="info",
    )
    install_log_redaction()  # after the Config: building it replaces uvicorn's log handlers
    return config


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(name)s: %(message)s")
    install_log_redaction()
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    import uvicorn

    server = uvicorn.Server(_server_config(build_app(settings), settings))
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    return 0 if server.started else 3  # 3: uvicorn's own code for a failed start


if __name__ == "__main__":
    raise SystemExit(main())
