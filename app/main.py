import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings
from app.db import make_recorder
from app.errors import error_response, register_error_handlers
from app.model_store import load_bundle
from app.recording import NullRecorder
from app.routes import health, meta, predict, search
from app.search import SearchIndex, load_vehicles, validate_vehicle_rows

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


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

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
        try:
            yield
        finally:
            close = getattr(recorder, "close", None)
            if close:
                close()  # stops the DB retry thread and disposes the pool

    docs_kwargs = (
        {"docs_url": None, "redoc_url": None, "openapi_url": None}
        if settings.env == "prod"
        else {}
    )
    app = FastAPI(title="Carvet", lifespan=lifespan, **docs_kwargs)
    app.state.settings = settings
    app.state.recorder = NullRecorder()
    register_error_handlers(app)
    app.add_middleware(BodyLimitMiddleware)
    app.include_router(predict.router)
    app.include_router(search.router)
    app.include_router(meta.router)
    app.include_router(health.router)
    return app


app = create_app()
