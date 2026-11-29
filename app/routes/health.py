import time

from fastapi import APIRouter, Request

from app.version import APP_VERSION

router = APIRouter()


@router.get("/health")
def health(request: Request) -> dict:
    state = request.app.state
    return {
        "status": "ok",
        "version": APP_VERSION,
        "model_version": state.bundle.card.version,
        "model_sha256_ok": True,  # startup fails closed otherwise, so serving implies it
        "search_rows": len(state.search.rows),
        "db": state.recorder.status,
        "uptime_s": int(time.time() - state.started_at),
    }
