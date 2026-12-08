import asyncio
import contextlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime, timedelta
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from prometheus_client import start_http_server
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.db import make_recorder
from app.logging_setup import ACCESS_LOGGER, configure_logging
from app.errors import error_response, register_error_handlers
from app.metrics import KNOWN_ROUTES, Metrics, flush_loop, flush_once
from app.model_store import load_bundle
from app.prom import PromMetrics
from app.recording import NullRecorder
from app.routes.internal import is_admin_host
from app.routes import health, internal, meta, predict, search
from app.search import SearchIndex, load_vehicles, validate_vehicle_rows
from app.version import APP_VERSION

MAX_BODY_BYTES = 2048


class BodyLimitMiddleware:
    """Reject bodies over MAX_BODY_BYTES with 413, by header or by actual streamed size."""

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_BODY_BYTES) -> None:
        self.app = app
        self.max_bytes = max_bytes

    async def _too_large(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope.setdefault("state", {})["error_codes"] = ["too_large"]
        response = error_response(
            413,
            [{"loc": [], "msg": f"Request body exceeds {self.max_bytes} bytes.", "type": "too_large"}],
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for name, value in scope["headers"]:
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    break  # fall through to the streamed check
                if declared > self.max_bytes:
                    await self._too_large(scope, receive, send)
                    return
        # Buffer up to the limit; abort as soon as it is exceeded.
        messages: list[Message] = []
        total = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                return  # client disconnected
            total += len(message.get("body", b""))
            if total > self.max_bytes:
                await self._too_large(scope, receive, send)
                return
            messages.append(message)
            if not message.get("more_body", False):
                break
        replay = iter(messages)

        async def replay_receive() -> Message:
            return next(replay, None) or await receive()

        await self.app(scope, replay_receive, send)


class MetricsMiddleware:
    """Outermost: counts and logs every HTTP request, including 404/413/422 and unhandled 500s."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        end: float | None = None
        status: int | None = None
        path = scope["path"].lower()
        if path.startswith("/internal") or path == "/":
            # Gate the admin paths ("/internal*" and the admin root "/") before routing, so wrong
            # methods or redirects cannot reveal that a route exists on the public hostname.
            host = dict(scope["headers"]).get(b"host", b"").decode("latin-1")
            if not is_admin_host(scope["app"].state.settings.admin_host, host):
                scope.setdefault("state", {})["error_codes"] = ["not_found"]
                response = error_response(
                    404, [{"loc": [], "msg": "Not found.", "type": "not_found"}]
                )
                original_send = send

                async def send(message: Message) -> None:  # noqa: F811
                    nonlocal status
                    if message["type"] == "http.response.start":
                        status = message["status"]
                    await original_send(message)

                try:
                    await response(scope, receive, send)
                finally:
                    if status is not None:
                        self._record(scope, status, (time.perf_counter() - start) * 1000)
                return

        answered_at: datetime | None = None

        async def send_wrapper(message: Message) -> None:
            nonlocal status, end, answered_at
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                # Background tasks run after this point; they must not count as request latency.
                end = time.perf_counter()
                answered_at = datetime.now(UTC)

        try:
            await self.app(scope, receive, send_wrapper)
        except Exception:
            # ServerErrorMiddleware (outside us) turns this into the 500 response. If a status was
            # already sent, the client got that one; record what it saw.
            if status is None:
                status = 500
                scope.setdefault("state", {}).setdefault("error_codes", ["internal_error"])
            raise
        finally:
            if status is not None:
                stop = end if end is not None else time.perf_counter()
                self._record(scope, status, (stop - start) * 1000, answered_at or datetime.now(UTC))

    @staticmethod
    def _record(scope: Scope, status: int, latency_ms: float, answered_at: datetime | None = None) -> None:
        try:
            route_obj = scope.get("route")
            # No route when a middleware answered before routing (for example 413 for a large body):
            # fall back to the path, so the request still counts under /predict and friends.
            path = getattr(route_obj, "path", None) or scope.get("path", "")
            first = path.strip("/").split("/")[0].lower()
            route = first if first in KNOWN_ROUTES else "other"
            codes = list(scope.get("state", {}).get("error_codes", []))
            app = scope["app"]
            # Count the request in the minute it was answered, not when its background task ended.
            app.state.metrics.observe(route, status, latency_ms, codes, now=answered_at)
            try:
                app.state.prom.observe(route, status, latency_ms, codes)
            except Exception as exc:
                logging.getLogger("carvet.prom").warning(
                    "prometheus observe failed: %s: %s", type(exc).__name__, exc
                )
            headers = {k: v for k, v in scope["headers"] if k == b"cf-ray"}
            request_id = headers.get(b"cf-ray", b"").decode("latin-1")[:64] or uuid.uuid4().hex
            bundle = getattr(app.state, "bundle", None)
            if status >= 500:
                log_level = "error"
            elif status >= 400:
                log_level = "warning"
            elif route == "health":
                log_level = "debug"
            else:
                log_level = "info"
            line = {
                "ts": datetime.now(UTC).isoformat(),
                "level": log_level,
                "request_id": request_id,
                "route": route,
                "status": status,
                "latency_ms": round(latency_ms, 2),
                "model_version": bundle.card.version if bundle else None,
            }
            getattr(logging.getLogger(ACCESS_LOGGER), log_level)(json.dumps(line))
        except Exception:
            logging.getLogger("carvet.metrics").exception("metrics middleware failed")


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Fail closed: any integrity error propagates and the server does not start.
        bundle = load_bundle(settings.models_dir, settings.model_version)
        card = bundle.card
        rows = load_vehicles(bundle.version_dir / card.vehicles_file, card.vehicles_sha256)  # 6.4 step 7
        validate_vehicle_rows(rows, bundle.allowed)
        app.state.started_at = time.time()
        app.state.bundle = bundle
        app.state.search = SearchIndex(rows)
        recorder = make_recorder(settings.db_url)
        app.state.recorder = recorder
        flusher = None
        if recorder.status != "disabled":
            flusher = asyncio.create_task(flush_loop(app))
        else:
            # No flush loop: completed minute buckets would never be drained, so discard them.
            # Totals for /internal/stats are unaffected.
            app.state.metrics.discard_completed = True
        if settings.metrics_port:
            try:
                server, thread = start_http_server(
                    settings.metrics_port, addr="0.0.0.0", registry=app.state.prom.registry
                )
                app.state.metrics_server = server
                app.state.metrics_thread = thread
            except Exception:
                logging.getLogger("carvet.prom").error(
                    "metrics server failed to start on port %s", settings.metrics_port, exc_info=True
                )
        try:
            yield
        finally:
            if app.state.metrics_server is not None:
                server = app.state.metrics_server
                thread = app.state.metrics_thread
                try:
                    server.shutdown()
                    server.server_close()
                    if thread is not None:
                        thread.join(timeout=5)
                except Exception:
                    logging.getLogger("carvet.prom").exception("metrics server shutdown failed")
                finally:
                    app.state.metrics_server = None
                    app.state.metrics_thread = None
            if flusher is not None:
                flusher.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await flusher
                # Write what is still in memory (the last completed minute and the current one), so
                # a restart or deploy does not lose them. The next process uses its own instance rows.
                await flush_once(app, datetime.now(UTC) + timedelta(minutes=1))
            close = getattr(recorder, "close", None)
            if close:
                close()  # stops the DB retry thread and disposes the pool

    docs_kwargs = (
        {"docs_url": None, "redoc_url": None, "openapi_url": None}
        if settings.env == "prod"
        else {}
    )
    app = FastAPI(title="Carvet", version=APP_VERSION, lifespan=lifespan, **docs_kwargs)
    app.state.settings = settings
    app.state.recorder = NullRecorder()
    app.state.metrics = Metrics()
    app.state.prom = PromMetrics(app)
    app.state.metrics_server = None
    app.state.metrics_thread = None
    register_error_handlers(app)
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(MetricsMiddleware)  # added last = outermost
    app.include_router(predict.router)
    app.include_router(search.router)
    app.include_router(meta.router)
    app.include_router(health.router)
    app.include_router(internal.router)
    app.include_router(internal.root_router)
    return app


app = create_app()
