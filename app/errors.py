"""One error shape for every status code (spec section 7.4)."""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.validation import InputRejected, PredictRequest


def error_response(status: int, errors: list[dict], headers: dict | None = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": errors}, headers=headers)


def _entry(loc: list[Any], msg: str, type_: str, ctx: dict | None = None) -> dict:
    entry: dict[str, Any] = {"loc": loc, "msg": msg, "type": type_}
    if ctx:
        entry["ctx"] = jsonable_encoder(ctx)
    return entry


def _set_codes(request: Request, codes: list[str]) -> None:
    request.state.error_codes = codes


QUERY_FIELDS = frozenset({"q", "year", "make", "model", "limit", "days"})


def _code(loc: list[Any], type_: str) -> str:
    # loc[-1] can be client-controlled (extra keys, JSON offsets); only known fields are kept.
    # Query parameters come first and carry a "query." prefix, so /vehicles?make=... never looks
    # like the same field missing from a /predict body.
    if loc and loc[0] == "query":
        if len(loc) == 2 and loc[1] in QUERY_FIELDS:
            return f"query.{loc[1]}:{type_}"
        return f"query:{type_}"
    if len(loc) > 1 and loc[-1] in PredictRequest.model_fields:
        return f"{loc[-1]}:{type_}"
    return f"body:{type_}" if loc else type_


async def _validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = [_entry(list(e["loc"]), e["msg"], e["type"], e.get("ctx")) for e in exc.errors()]
    _set_codes(request, [_code(e["loc"], e["type"]) for e in errors])
    return error_response(422, errors)


async def _rejected_handler(request: Request, exc: InputRejected) -> JSONResponse:
    _set_codes(request, [e.code for e in exc.errors])
    return error_response(
        422, [_entry(["body", e.field], e.msg, e.type, e.ctx) for e in exc.errors]
    )


_HTTP_TYPES = {404: "not_found", 405: "method_not_allowed", 413: "too_large", 429: "rate_limited"}


async def _http_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    type_ = _HTTP_TYPES.get(exc.status_code, "http_error")
    msg = exc.detail if isinstance(exc.detail, str) else type_
    _set_codes(request, [type_])
    # Keep the exception's headers, such as Allow on a 405 (RFC 9110).
    return error_response(exc.status_code, [_entry([], msg, type_)], headers=getattr(exc, "headers", None))


async def _unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
    _set_codes(request, ["internal_error"])
    return error_response(500, [_entry([], "Internal server error.", "internal_error")])


def register_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, _validation_handler)
    app.add_exception_handler(InputRejected, _rejected_handler)
    app.add_exception_handler(StarletteHTTPException, _http_handler)
    app.add_exception_handler(Exception, _unhandled_handler)
