from fastapi import APIRouter, Depends, Request
from starlette.exceptions import HTTPException


def is_admin_host(admin_host: str, host_header: str) -> bool:
    """True only if CARVET_ADMIN_HOST is set and equals the Host header (port ignored, case-insensitive)."""
    admin = admin_host.strip().lower()
    host = host_header.rsplit(":", 1)[0].strip().lower()
    return bool(admin) and host == admin


def require_admin_host(request: Request) -> None:
    # Defence in depth: MetricsMiddleware already gates every /internal* path before routing.
    if not is_admin_host(request.app.state.settings.admin_host, request.headers.get("host", "")):
        raise HTTPException(status_code=404, detail="Not found.")


router = APIRouter(prefix="/internal", include_in_schema=False, dependencies=[Depends(require_admin_host)])


@router.get("/stats")
def stats(request: Request) -> dict:
    return request.app.state.metrics.snapshot()
