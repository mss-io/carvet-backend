from fastapi import APIRouter, Depends, Request
from starlette.exceptions import HTTPException


def require_admin_host(request: Request) -> None:
    """404 unless CARVET_ADMIN_HOST is set and equals the Host header (port ignored)."""
    admin = request.app.state.settings.admin_host.strip().lower()
    host = request.headers.get("host", "").rsplit(":", 1)[0].strip().lower()
    if not admin or host != admin:
        raise HTTPException(status_code=404, detail="Not found.")


router = APIRouter(prefix="/internal", include_in_schema=False, dependencies=[Depends(require_admin_host)])


@router.get("/stats")
def stats(request: Request) -> dict:
    return request.app.state.metrics.snapshot()
