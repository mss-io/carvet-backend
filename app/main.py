from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.config import Settings
from app.model_store import load_bundle


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Fail closed: any integrity error propagates and the server does not start.
        app.state.bundle = load_bundle(settings.models_dir, settings.model_version)
        yield

    docs_kwargs = (
        {"docs_url": None, "redoc_url": None, "openapi_url": None}
        if settings.env == "prod"
        else {}
    )
    app = FastAPI(title="Carvet", lifespan=lifespan, **docs_kwargs)
    app.state.settings = settings
    return app


app = create_app()
