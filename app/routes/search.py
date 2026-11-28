from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Query, Request
from fastapi.exceptions import RequestValidationError

from app.errors import error_response
from app.search import MAX_LIMIT, prepare_query

router = APIRouter()

MIN_QUERY, MAX_QUERY = 2, 50


@router.get("/search")
def search(
    request: Request,
    background_tasks: BackgroundTasks,
    q: str,
    year: int | None = None,
    make: str | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = MAX_LIMIT,
) -> dict:
    query = q.strip()
    if not MIN_QUERY <= len(query) <= MAX_QUERY:
        raise RequestValidationError([{
            "loc": ("query", "q"),
            "msg": f"Search text must be {MIN_QUERY} to {MAX_QUERY} characters.",
            "type": "query_length",
            "ctx": {"min": MIN_QUERY, "max": MAX_QUERY},
        }])
    prepared = prepare_query(query)  # normalized, aliased and bounded once, used for both paths
    hits, best = request.app.state.search.search_prepared(prepared, year=year, make=make, limit=limit)
    # A miss is a name that matched no car. With a year or make filter the name may be fine and the
    # filter removed the hits, so only unfiltered searches count as alias candidates.
    if not hits and prepared and year is None and make is None:
        background_tasks.add_task(request.app.state.recorder.record_search_miss, prepared, best)
    return {
        "query": query,
        "results": [
            {"make": h.make, "model": h.model, "score": h.score, "years": h.years} for h in hits
        ],
    }


@router.get("/vehicles")
def vehicles(request: Request, make: str, model: str, year: int) -> dict:
    rows = request.app.state.search.variants(make, model, year)
    if rows is None:
        # Same response as any 404, but its own metrics code: an unknown car name is a user lookup,
        # not someone opening an address that does not exist.
        request.state.error_codes = ["vehicle_not_found"]
        return error_response(404, [{"loc": [], "msg": "Unknown make or model.", "type": "not_found"}])
    return {"results": [r.to_api() for r in rows]}
