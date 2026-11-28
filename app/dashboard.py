"""Dashboard queries (spec section 10): SQLAlchemy Core only, portable across MySQL and SQLite."""

from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, func, select

from app.db import prediction_log, request_metrics, search_miss
from app.model_store import FIELD_TO_COLUMN, ModelCard
from app.search import SearchIndex

TOP_N = 20
DRIFT_POINTS = 0.10
BAND_YEARS = 5
MIX_FIELDS = ("fuel_type", "make", "vehicle_class")
TOP_MAKES = 10


def _band(year: int) -> str:
    start = year - year % BAND_YEARS
    return f"{start}-{start + BAND_YEARS - 1}"


def _shares(counts: Counter) -> dict[str, float]:
    total = sum(counts.values())
    return {k: v / total for k, v in counts.items()} if total else {}


def _mix(logged: Counter, training: Counter) -> dict[str, dict[str, float]]:
    log_s, train_s = _shares(logged), _shares(training)
    values = sorted(set(log_s) | set(train_s))
    return {v: {"logged_share": log_s.get(v, 0.0), "training_share": train_s.get(v, 0.0)} for v in values}


def _traffic(conn, since: datetime) -> list[dict]:
    t = request_metrics.c
    rows = conn.execute(
        select(t.minute, t.route, t.count, t.status_2xx, t.status_4xx, t.status_5xx, t.p50_ms, t.p95_ms)
        .where(t.minute >= since)
        .order_by(t.minute, t.route)
    ).mappings()
    return [dict(r) for r in rows]


def _errors(conn, since: datetime) -> list[dict]:
    c = request_metrics.c
    totals: Counter = Counter()
    for (codes,) in conn.execute(select(c.error_codes).where(c.minute >= since, c.error_codes.is_not(None))):
        if isinstance(codes, dict):
            totals.update({k: int(v) for k, v in codes.items()})
    ranked = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:TOP_N]
    return [{"code": k, "count": v} for k, v in ranked]


def _misses(conn, since: datetime) -> list[dict]:
    c = search_miss.c
    n = func.count().label("n")
    rows = conn.execute(
        select(c.normalized_query, n)
        .where(c.created_at >= since)
        .group_by(c.normalized_query)
        .order_by(n.desc(), c.normalized_query)
        .limit(TOP_N)
    )
    return [{"query": q, "count": int(count)} for q, count in rows]


def _grouped(conn, column, since: datetime, version: str) -> Counter:
    p = prediction_log.c
    rows = conn.execute(
        select(column, func.count())
        .where(p.created_at >= since, p.model_version == version)  # only the model being served
        .group_by(column)
    )
    return Counter({str(v): int(n) for v, n in rows})


def _input_mix(conn, since: datetime, index: SearchIndex, card: ModelCard) -> dict:
    mix: dict = {}
    for field in MIX_FIELDS:
        training = Counter(card.category_counts.get(FIELD_TO_COLUMN[field], {}))
        mix[field] = _mix(_grouped(conn, prediction_log.c[field], since, card.version), training)
    logged_years = Counter()
    for year, n in _grouped(conn, prediction_log.c.model_year, since, card.version).items():
        logged_years[_band(int(year))] += n
    # The card has no year counts, so the vehicles CSV rows in the search index stand in as
    # the training proxy for the model_year band.
    mix["model_year"] = _mix(logged_years, Counter(_band(r.model_year) for r in index.rows))
    flags: list[str] = []
    if sum(logged_years.values()):  # no logged rows means no evidence, so no flags
        for field in (*MIX_FIELDS, "model_year"):
            for value, s in mix[field].items():
                if abs(s["logged_share"] - s["training_share"]) > DRIFT_POINTS:
                    flags.append(f"{field}:{value}")
    mix["drift_flags"] = flags
    if not sum(logged_years.values()):
        # Nothing logged in the period: show "No requests yet" rather than an alphabetical top 10 at 0%.
        for field in (*MIX_FIELDS, "model_year"):
            mix[field] = {}
        return mix
    # Top makes for display, plus every flagged make, so a warning always has a row to point at.
    top = sorted(mix["make"].items(), key=lambda kv: (-kv[1]["logged_share"], kv[0]))[:TOP_MAKES]
    flagged = {f.split(":", 1)[1] for f in flags if f.startswith("make:")}
    shown = dict(top) | {k: v for k, v in mix["make"].items() if k in flagged}
    mix["make"] = dict(sorted(shown.items()))
    return mix


def _accuracy(conn, since: datetime, index: SearchIndex, card: ModelCard) -> dict:
    p = prediction_log.c
    errors = []
    for vehicle_id, fuel_pred in conn.execute(
        # Only the model being served: its vehicle IDs and thresholds do not apply to older versions.
        select(p.vehicle_id, p.fuel_pred).where(
            p.created_at >= since, p.vehicle_id.is_not(None), p.model_version == card.version
        )
    ):
        row = index.get(vehicle_id)
        if row is not None:
            errors.append(fuel_pred - row.official_fuel)
    n = len(errors)
    tc = card.metrics.time_check
    return {
        "n": n,
        "mae": sum(abs(e) for e in errors) / n if n else None,
        "rmse": (sum(e * e for e in errors) / n) ** 0.5 if n else None,
        "threshold_mae": tc.mae,
        "threshold_rmse": tc.rmse,
    }


def fetch_dashboard(engine: Engine, days: int, index: SearchIndex, card: ModelCard) -> dict:
    # Start at the first chart bucket (hour, 6 hours or day), so its first point is a whole period.
    unit = "day" if days >= 30 else "6 hours" if days >= 7 else "hour"
    since = _bucket_start(datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days), unit)
    with engine.connect() as conn:
        return {
            "days": days,
            "traffic": _traffic(conn, since),
            "errors": _errors(conn, since),
            "search_misses": _misses(conn, since),
            "search_miss_total": int(
                conn.execute(select(func.count()).select_from(search_miss).where(search_miss.c.created_at >= since))
                .scalar() or 0
            ),
            "input_mix": _input_mix(conn, since, index, card),
            "accuracy": _accuracy(conn, since, index, card),
        }


def bucket_traffic(rows: list[dict], days: int) -> list[dict]:
    """Roll per-minute rows up per route: minutes for 1 d, hours for 7 d, days for 30 d.

    p50 is the request-weighted mean of the minute p50s; p95 is the worst minute's p95.
    """
    unit = {1: "minute", 7: "hour"}.get(days, "day")
    out: dict[tuple[str, str], dict] = {}
    for r in rows:
        m = r["minute"]
        if unit == "hour":
            m = m.replace(minute=0)
        elif unit == "day":
            m = m.replace(hour=0, minute=0)
        label = m.strftime("%Y-%m-%d %H:%M")
        b = out.setdefault(
            (label, r["route"]),
            {"bucket": label, "route": r["route"], "count": 0, "ok": 0, "err_4xx": 0, "err_5xx": 0,
             "_p50w": 0.0, "_p50n": 0, "p95_ms": None},
        )
        b["count"] += r["count"]
        b["ok"] += r["status_2xx"]
        b["err_4xx"] += r["status_4xx"]
        b["err_5xx"] += r["status_5xx"]
        if r["p50_ms"] is not None:
            b["_p50w"] += r["p50_ms"] * r["count"]
            b["_p50n"] += r["count"]
        if r["p95_ms"] is not None:
            b["p95_ms"] = max(b["p95_ms"] or 0.0, r["p95_ms"])
    result = []
    for key in sorted(out):
        b = out[key]
        w, n = b.pop("_p50w"), b.pop("_p50n")
        b["p50_ms"] = round(w / n, 2) if n else None
        result.append(b)
    return result


def route_series(buckets: list[dict]) -> dict:
    """Chart shape: shared bucket labels plus, per route, one value list aligned to the labels."""
    labels = sorted({b["bucket"] for b in buckets})
    pos = {label: i for i, label in enumerate(labels)}
    routes: dict[str, dict[str, list]] = {}
    for b in buckets:
        s = routes.setdefault(
            b["route"], {k: [None] * len(labels) for k in ("count", "errors", "p50_ms", "p95_ms")}
        )
        i = pos[b["bucket"]]
        s["count"][i] = b["count"]
        s["errors"][i] = b["err_4xx"] + b["err_5xx"]
        s["p50_ms"][i] = b["p50_ms"]
        s["p95_ms"][i] = b["p95_ms"]
    return {"labels": labels, "routes": dict(sorted(routes.items()))}


def route_totals(rows: list[dict]) -> list[dict]:
    totals: dict[str, dict] = {}
    for r in rows:
        t = totals.setdefault(r["route"], {"route": r["route"], "count": 0, "err_4xx": 0, "err_5xx": 0})
        t["count"] += r["count"]
        t["err_4xx"] += r["status_4xx"]
        t["err_5xx"] += r["status_5xx"]
    return sorted(totals.values(), key=lambda t: t["route"])


# ---- Plain-language summary and chart series for the dashboard page ----

# Routes people use (through the web app) versus traffic the system makes itself.
USER_ROUTES = {"predict": "predictions", "search": "searches", "vehicles": "searches", "meta": "form_loads"}
FIELD_LABELS = {
    "model_year": "Model year", "make": "Make", "vehicle_class": "Vehicle class", "engine_size_l": "Engine size",
    "cylinders": "Cylinders", "transmission": "Transmission", "fuel_type": "Fuel type", "vehicle_id": "Vehicle ID",
    "q": "Search text", "year": "Year filter", "model": "Model", "limit": "Result limit", "days": "Date range",
}
_TYPE_TEXT = {
    "unknown_category": "{f} is not a value the model knows",
    "int_type": "{f} must be a whole number",
    "int_parsing": "{f} must be a whole number",
    "float_type": "{f} must be a number",
    "float_parsing": "{f} must be a number",
    "finite_number": "{f} must be a real number",
    "string_type": "{f} must be text",
    "missing": "{f} was missing",
    "literal_error": "{f} has a value that is not allowed",
}
_WHOLE_TEXT = {
    "body:extra_forbidden": "The request had a field the API does not accept",
    "body:json_invalid": "The request was not valid JSON",
    "body:model_attributes_type": "The request body was not a JSON object",
    "not_found": "Someone opened an address that does not exist",
    "vehicle_not_found": "Someone looked up a car name that does not exist",
    "method_not_allowed": "The request used the wrong method",
    "too_large": "The request was too large",
    "rate_limited": "Too many requests from one place",
    "internal_error": "The service failed while answering",
}
STATUS_RANK = {"good": 0, "neutral": 0, "warning": 1, "critical": 2}
FEW_ROWS = 30


_BODY_FIELDS = frozenset({"model_year", "make", "vehicle_class", "engine_size_l", "cylinders", "transmission",
                          "fuel_type", "vehicle_id"})


def describe_error(code: str) -> str:
    """Turn an error code such as 'model_year:out_of_range:2027' into a short sentence.

    Query-parameter codes start with "query." (for example 'query.make:missing' from /vehicles);
    when the field name also exists in the /predict body, the sentence says where it came from.
    """
    if code in _WHOLE_TEXT:
        return _WHOLE_TEXT[code]
    if code.startswith("query."):
        text = describe_error(code[len("query."):])
        return f"{text} (in a search or car lookup)" if code[6:].partition(":")[0] in _BODY_FIELDS else text
    field, _, rest = code.partition(":")
    kind, _, value = rest.partition(":")
    name = FIELD_LABELS.get(field, field.replace("_", " ").capitalize())
    if kind == "out_of_range":
        year = f" {value}" if value and value != "other" else ""
        if field == "model_year":
            return f"{name}{year} is outside the years the model knows"
        return f"{name} is outside the range the model knows"
    if kind == "query_length":
        return f"{name} was too short or too long"
    if kind in _TYPE_TEXT:
        return _TYPE_TEXT[kind].format(f=name)
    return f"{name}: {kind.replace('_', ' ')}" if kind else code.replace("_", " ")


def _bucket_start(minute: datetime, unit: str) -> datetime:
    if unit == "hour":
        return minute.replace(minute=0)
    if unit == "6 hours":
        return minute.replace(hour=minute.hour - minute.hour % 6, minute=0)
    return minute.replace(hour=0, minute=0)


def activity_series(rows: list[dict], days: int, now: datetime | None = None) -> dict:
    """Chart series over the whole range: one point per hour (1 day), 6 hours (7 days) or day (30 days).

    Empty periods are zero (counts) or None (timings), so the time axis never skips a gap.
    """
    unit = "day" if days >= 30 else "6 hours" if days >= 7 else "hour"
    step = {"day": timedelta(days=1), "6 hours": timedelta(hours=6), "hour": timedelta(hours=1)}[unit]
    end = _bucket_start((now or datetime.now(UTC).replace(tzinfo=None)).replace(second=0, microsecond=0), unit)
    start = _bucket_start(end - timedelta(days=days), unit)
    labels, t = [], start
    while t <= end:
        labels.append(t.strftime("%Y-%m-%dT%H:%M:00Z"))
        t += step
    pos = {label: i for i, label in enumerate(labels)}
    n = len(labels)
    out = {k: [0] * n for k in ("predictions", "searches", "form_loads", "rejected", "failed")}
    p50w, p50n, slowest = [0.0] * n, [0] * n, [None] * n
    for r in rows:
        i = pos.get(_bucket_start(r["minute"], unit).strftime("%Y-%m-%dT%H:%M:00Z"))
        if i is None:
            continue
        group = USER_ROUTES.get(r["route"])
        if group:
            out[group][i] += r["count"]
            out["rejected"][i] += r["status_4xx"]
        out["failed"][i] += r["status_5xx"]
        if r["route"] == "predict":
            if r["p50_ms"] is not None:
                p50w[i] += r["p50_ms"] * r["count"]
                p50n[i] += r["count"]
            if r["p95_ms"] is not None:
                slowest[i] = max(slowest[i] or 0.0, r["p95_ms"])
    out["typical_ms"] = [round(w / c, 1) if c else None for w, c in zip(p50w, p50n)]
    out["slowest_ms"] = slowest
    out["labels"] = labels
    out["unit"] = unit
    return out


def summarize(rows: list[dict], data: dict) -> dict:
    """Totals and plain-language checks for the top of the dashboard."""
    totals = {"predictions": 0, "searches": 0, "form_loads": 0, "health_checks": 0, "rejected": 0, "failed": 0}
    p50w, p50n, slowest = 0.0, 0, None
    for r in rows:
        group = USER_ROUTES.get(r["route"])
        if group:
            totals[group] += r["count"]
            totals["rejected"] += r["status_4xx"]
        elif r["route"] == "health":
            totals["health_checks"] += r["count"]
        totals["failed"] += r["status_5xx"]
        if r["route"] == "predict":
            if r["p50_ms"] is not None:
                p50w += r["p50_ms"] * r["count"]
                p50n += r["count"]
            if r["p95_ms"] is not None:
                slowest = max(slowest or 0.0, r["p95_ms"])
    user = totals["predictions"] + totals["searches"] + totals["form_loads"]
    totals["user_requests"] = user

    checks = []
    failed = totals["failed"]
    checks.append({
        "key": "failures", "title": "Service failures",
        "status": "good" if failed == 0 else "critical",
        "value": "None" if failed == 0 else f"{failed:,} failed",
        "note": "The service answered every request without crashing." if failed == 0
        else "Some requests failed on the server. Check the logs (kubectl logs or docker compose logs).",
    })

    acc = data["accuracy"]
    if not acc["n"] or acc["mae"] is None:
        checks.append({
            "key": "accuracy", "title": "Prediction accuracy", "status": "neutral", "value": "No data yet",
            "note": "Accuracy is measured when someone picks a real vehicle in search and then predicts it. "
                    "None of those happened in this period.",
        })
    else:
        ok = acc["mae"] <= acc["threshold_mae"]
        rough = f" Based on only {acc['n']} predictions, so treat it as rough." if acc["n"] < FEW_ROWS else ""
        checks.append({
            "key": "accuracy", "title": "Prediction accuracy", "status": "good" if ok else "warning",
            "value": f"{acc['mae']:.2f} L/100 km off on average",
            "note": (f"Within the {acc['threshold_mae']} L/100 km the model was tested at." if ok
                     else f"Higher than the {acc['threshold_mae']} L/100 km the model was tested at. "
                          "Investigate before it grows (see the monthly protocol).") + rough,
        })

    flags = data["input_mix"]["drift_flags"]
    names = sorted({FIELD_LABELS.get(f.split(":", 1)[0], f) for f in flags})
    checks.append({
        "key": "drift", "title": "Cars people ask about",
        "status": "good" if not flags else "warning",
        "value": "Similar to the training data" if not flags else f"{len(flags)} value(s) differ",
        "note": "The mix of cars in real requests looks like the cars the model learned from." if not flags
        else f"{', '.join(names)}: real requests differ from the training data by more than 10 points. "
             "Predictions for unusual cars can be less reliable.",
    })

    # The total of every miss in the period; the list itself only shows the top 20 queries.
    misses = data.get("search_miss_total", sum(m["count"] for m in data["search_misses"]))
    checks.append({
        "key": "misses", "title": "Searches with no result", "status": "neutral",
        "value": f"{misses:,}" if misses else "None",
        "note": "Names people typed that matched no car. Frequent ones may need a new alternative spelling."
        if misses else "Every search found at least one car.",
    })

    overall = max((c["status"] for c in checks), key=lambda s: STATUS_RANK[s])
    overall = "good" if overall == "neutral" else overall
    headline = {
        "good": "Everything is working normally.",
        "warning": "Working, but something needs a look.",
        "critical": "Needs attention: the service had failures.",
    }[overall]
    return {
        "totals": totals,
        "rejected_share": totals["rejected"] / user if user else None,
        "typical_ms": round(p50w / p50n, 1) if p50n else None,
        "slowest_ms": slowest,
        "checks": checks,
        "overall": overall,
        "headline": headline,
    }
