import logging
from pathlib import Path

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse
from fastapi.exceptions import RequestValidationError
from fastapi.templating import Jinja2Templates
from starlette.exceptions import HTTPException

from app.dashboard import (
    activity_series,
    bucket_traffic,
    describe_error,
    fetch_dashboard,
    route_totals,
    summarize,
)

logger = logging.getLogger("carvet.dashboard")
templates = Jinja2Templates(directory=Path(__file__).resolve().parent.parent / "templates")
RANGES = (1, 7, 30)
MIX_FIELDS = ["fuel_type", "make", "vehicle_class", "model_year"]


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

# The bare admin hostname (https://carvet-admin.<domain>/) opens the dashboard. On any other host,
# "/" stays a plain 404, so the public API hostname shows nothing new.
root_router = APIRouter(include_in_schema=False)


@root_router.get("/")
def admin_root(request: Request):
    require_admin_host(request)
    return RedirectResponse("/internal/dashboard", status_code=307)


@router.get("/stats")
def stats(request: Request) -> dict:
    return request.app.state.metrics.snapshot()


@router.get("/dashboard")
def dashboard(request: Request, days: int = 1):
    if days not in RANGES:
        raise RequestValidationError(
            [{"type": "literal_error", "loc": ("query", "days"), "msg": "days must be 1, 7 or 30", "input": days}]
        )
    state = request.app.state
    # Cloudflare Access adds the signed-in email; it is only shown, never used to decide access.
    user_email = request.headers.get("cf-access-authenticated-user-email", "").strip()[:254]
    ctx: dict = {"days": days, "status": "ok", "mix_fields": MIX_FIELDS, "user_email": user_email}
    engine = getattr(state.recorder, "engine", None)
    if engine is None:
        ctx["status"] = "disabled"
    else:
        try:
            card = state.bundle.card
            data = fetch_dashboard(engine, days, state.search, card)
            errors = [{**e, "text": describe_error(e["code"])} for e in data["errors"]]
            activity = activity_series(data["traffic"], days)
            ctx.update(
                data=data,
                buckets=bucket_traffic(data["traffic"], days),
                routes=route_totals(data["traffic"]),
                summary=summarize(data["traffic"], data),
                errors=errors,
                activity=activity,
                fuel_labels=card.fuel_labels,
                chart_data={
                    "activity": activity,
                    "errors": errors,
                    "mix": data["input_mix"],
                    "mix_fields": MIX_FIELDS,
                    "fuel_labels": card.fuel_labels,
                },
            )
        except Exception:
            logger.exception("dashboard query failed")
            ctx = {"days": days, "status": "unavailable", "mix_fields": MIX_FIELDS, "user_email": user_email}
    return templates.TemplateResponse(request, "dashboard.html", ctx)
