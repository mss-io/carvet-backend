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


def _grouped(conn, column, since: datetime) -> Counter:
    p = prediction_log.c
    rows = conn.execute(select(column, func.count()).where(p.created_at >= since).group_by(column))
    return Counter({str(v): int(n) for v, n in rows})


def _input_mix(conn, since: datetime, index: SearchIndex, card: ModelCard) -> dict:
    mix: dict = {}
    for field in MIX_FIELDS:
        training = Counter(card.category_counts.get(FIELD_TO_COLUMN[field], {}))
        mix[field] = _mix(_grouped(conn, prediction_log.c[field], since), training)
    logged_years = Counter()
    for year, n in _grouped(conn, prediction_log.c.model_year, since).items():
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
    # Top makes only for display; drift flags above were computed over every make.
    top = sorted(mix["make"].items(), key=lambda kv: (-kv[1]["logged_share"], kv[0]))[:TOP_MAKES]
    mix["make"] = dict(sorted(top))
    return mix


def _accuracy(conn, since: datetime, index: SearchIndex, card: ModelCard) -> dict:
    p = prediction_log.c
    errors = []
    for vehicle_id, fuel_pred in conn.execute(
        select(p.vehicle_id, p.fuel_pred).where(p.created_at >= since, p.vehicle_id.is_not(None))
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
    since = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=days)
    with engine.connect() as conn:
        return {
            "days": days,
            "traffic": _traffic(conn, since),
            "errors": _errors(conn, since),
            "search_misses": _misses(conn, since),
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
