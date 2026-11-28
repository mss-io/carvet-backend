from fastapi import FastAPI

from app.config import Settings


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    docs_kwargs = (
        {"docs_url": None, "redoc_url": None, "openapi_url": None}
        if settings.env == "prod"
        else {}
    )
    app = FastAPI(title="Carvet", **docs_kwargs)
    app.state.settings = settings
    return app


app = create_app()
