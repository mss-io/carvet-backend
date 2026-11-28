from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from app.config import Settings
from app.dashboard import fetch_dashboard
from app.db import metadata, prediction_log, request_metrics, search_miss
from app.main import create_app

ADMIN = "carvet-admin.test"


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _pred(index, vehicle_id=None, fuel_pred=8.0, fuel_type="X", make="Toyota", year=2020, at=None):
    return {
        "created_at": at or _now(), "model_version": "v1", "model_year": year, "make": make,
        "vehicle_class": "Compact", "engine_size_l": 2.0, "cylinders": 4, "transmission": "AV",
        "fuel_type": fuel_type, "fuel_pred": fuel_pred, "co2_pred": 180.0, "warning_codes": None,
        "latency_ms": 1.0, "vehicle_id": vehicle_id,
    }


@pytest.fixture
def seeded(sqlite_recorder, client):
    index, card = client.app.state.search, client.app.state.bundle.card
    a, b = index.rows[0], index.rows[1]
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(insert(prediction_log), [
            _pred(index, a.vehicle_id, a.official_fuel + 0.2, fuel_type="E"),
            _pred(index, b.vehicle_id, b.official_fuel - 0.4, fuel_type="E"),
            _pred(index, None, 9.0, fuel_type="E"),
            _pred(index, a.vehicle_id, 1.0, fuel_type="E", at=_now() - timedelta(days=10)),
        ])
        conn.execute(insert(search_miss), [
            {"created_at": _now(), "normalized_query": q, "best_score": 10.0}
            for q in ["zzz", "foo", "foo", "bar", "bar", "bar"]
        ])
        conn.execute(insert(request_metrics), [
            {"minute": _now().replace(second=0, microsecond=0), "route": "predict", "count": 5,
             "status_2xx": 3, "status_4xx": 2, "status_5xx": 0, "p50_ms": 4.0, "p95_ms": 9.0,
             "error_codes": {"model_year:out_of_range:2027": 2}, "db_write_failures": 0},
        ])
    return lambda days=1: fetch_dashboard(sqlite_recorder.engine, days, index, card)


def test_accuracy_mae(seeded, client):
    acc = seeded(1)["accuracy"]
    card = client.app.state.bundle.card
    assert acc["n"] == 2
    assert acc["mae"] == pytest.approx(0.3)
    assert acc["threshold_mae"] == card.metrics.time_check.mae == 0.617
    assert acc["threshold_rmse"] == card.metrics.time_check.rmse == 0.888


def test_accuracy_window_and_empty(seeded, sqlite_recorder, client):
    assert seeded(30)["accuracy"]["n"] == 3  # the 10-day-old row joins in
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(prediction_log.delete())
    acc = seeded(1)["accuracy"]
    assert acc["n"] == 0 and acc["mae"] is None


def test_drift_flag(seeded):
    mix = seeded(1)["input_mix"]
    assert mix["fuel_type"]["E"]["logged_share"] == 1.0
    assert "fuel_type:E" in mix["drift_flags"]
    assert set(mix) >= {"fuel_type", "make", "vehicle_class", "model_year", "drift_flags"}
    assert "2020-2024" in mix["model_year"]


def test_no_logged_rows_no_drift(seeded, sqlite_recorder):
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(prediction_log.delete())
    assert seeded(1)["input_mix"]["drift_flags"] == []


def test_top_misses(seeded):
    misses = seeded(1)["search_misses"]
    assert [(m["query"], m["count"]) for m in misses] == [("bar", 3), ("foo", 2), ("zzz", 1)]


def test_errors_and_traffic(seeded):
    d = seeded(1)
    assert d["errors"] == [{"code": "model_year:out_of_range:2027", "count": 2}]
    assert d["traffic"][0]["route"] == "predict" and d["traffic"][0]["count"] == 5


@pytest.fixture
def admin_client_db(fake_models_dir, sqlite_recorder):
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN)
    with TestClient(create_app(s), headers={"host": ADMIN}) as c:
        c.app.state.recorder = sqlite_recorder
        yield c


@pytest.fixture
def admin_client(fake_models_dir):
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN)
    with TestClient(create_app(s), headers={"host": ADMIN}) as c:
        yield c


def test_dashboard_page(admin_client_db, sqlite_recorder):
    a = admin_client_db.app.state.search.rows[0]
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(insert(prediction_log).values(**_pred(None, a.vehicle_id, a.official_fuel + 0.1)))
    r = admin_client_db.get("/internal/dashboard")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "Carvet monitoring" in r.text and "chart" in r.text
    assert "Chart.js/4.4.1/chart.umd.min.js" in r.text
    for d in (1, 7, 30):
        assert f"days={d}" in r.text
    assert admin_client_db.get("/internal/dashboard?days=30").status_code == 200


def test_dashboard_bad_days(admin_client_db):
    r = admin_client_db.get("/internal/dashboard?days=3")
    assert r.status_code == 422 and "detail" in r.json()
    codes = admin_client_db.app.state.metrics.snapshot()["routes"]["internal"]["error_codes"]
    assert any(c.startswith("query.days:") for c in codes) and not any(c.startswith("body:") for c in codes)


def test_dashboard_db_disabled(admin_client):
    r = admin_client.get("/internal/dashboard")
    assert r.status_code == 200 and "Database not configured" in r.text


def test_dashboard_db_unavailable(fake_models_dir, caplog):
    from sqlalchemy import create_engine
    from app.db import DbRecorder
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN)
    with TestClient(create_app(s), headers={"host": ADMIN}) as c:
        rec = DbRecorder(create_engine("sqlite://"))  # no tables: every query fails
        c.app.state.recorder = rec
        r = c.get("/internal/dashboard")
        rec.close()
    assert r.status_code == 200 and "Database unavailable" in r.text
    assert any("dashboard query failed" in m for m in caplog.messages)


def test_dashboard_hidden(client):
    assert client.get("/internal/dashboard").status_code == 404


def test_per_route_buckets():
    from app.dashboard import bucket_traffic, route_series

    t0 = datetime(2026, 1, 1, 10, 0)
    def row(minute, route, count, e4=0, p50=2.0, p95=5.0):
        return {"minute": minute, "route": route, "count": count, "status_2xx": count - e4,
                "status_4xx": e4, "status_5xx": 0, "p50_ms": p50, "p95_ms": p95}
    rows = [
        row(t0, "predict", 3), row(t0, "search", 4, e4=1),
        row(t0 + timedelta(minutes=1), "predict", 5, p95=9.0), row(t0 + timedelta(minutes=1), "search", 2),
    ]
    b = bucket_traffic(rows, 1)
    got = {(x["bucket"], x["route"]): (x["count"], x["err_4xx"]) for x in b}
    assert got == {("2026-01-01 10:00", "predict"): (3, 0), ("2026-01-01 10:00", "search"): (4, 1),
                   ("2026-01-01 10:01", "predict"): (5, 0), ("2026-01-01 10:01", "search"): (2, 0)}
    hourly = {(x["route"]): x for x in bucket_traffic(rows, 7)}
    assert hourly["predict"]["count"] == 8 and hourly["predict"]["p95_ms"] == 9.0
    s = route_series(b)
    assert s["labels"] == ["2026-01-01 10:00", "2026-01-01 10:01"]
    assert s["routes"]["predict"]["count"] == [3, 5] and s["routes"]["search"]["errors"] == [1, 0]


def test_top_makes_capped_but_drift_uses_all(seeded, sqlite_recorder, client):
    index, card = client.app.state.search, client.app.state.bundle.card
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(prediction_log.delete())
        conn.execute(insert(prediction_log), [
            _pred(index, make=f"MAKE{i:02d}") for i in range(12)
        ])
    mix = seeded(1)["input_mix"]
    flagged = {f.split(":", 1)[1] for f in mix["drift_flags"] if f.startswith("make:")}
    assert len(mix["make"]) == len({f"MAKE{i:02d}" for i in range(10)} | flagged)  # top 10 + every flagged make
    assert len(mix["fuel_type"]) >= 1 and "2020-2024" in mix["model_year"]
    # every make is ~8% logged vs 0% training: not drifting; make one huge and one rare drifting
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(prediction_log.delete())
        conn.execute(insert(prediction_log), [_pred(index, make=f"TOP{i}") for i in range(10)] * 5
                     + [_pred(index, make="Toyota")] * 40)
    mix = seeded(1)["input_mix"]
    assert "make:Toyota" in mix["drift_flags"] and "Toyota" in mix["make"]
    assert len(mix["make"]) >= 10


@pytest.mark.parametrize("target", ["bucket_traffic", "route_totals", "summarize", "activity_series"])
def test_dashboard_helper_failure_is_not_500(admin_client_db, monkeypatch, target):
    import app.routes.internal as internal

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(internal, target, boom)
    r = admin_client_db.get("/internal/dashboard")
    assert r.status_code == 200 and "Database unavailable" in r.text


# ---- plain-language summary and chart series (dashboard redesign) ----

from app.dashboard import activity_series, describe_error, summarize  # noqa: E402


def _row(minute, route, count, ok=None, r4=0, r5=0, p50=None, p95=None):
    return {"minute": minute, "route": route, "count": count, "status_2xx": count - r4 - r5 if ok is None else ok,
            "status_4xx": r4, "status_5xx": r5, "p50_ms": p50, "p95_ms": p95}


NOW = datetime(2026, 1, 2, 12, 30)


def test_activity_series_groups_routes_and_fills_empty_hours():
    rows = [
        _row(NOW - timedelta(minutes=5), "predict", 4, r4=1, p50=10.0, p95=30.0),
        _row(NOW - timedelta(minutes=4), "predict", 2, p50=20.0, p95=50.0),
        _row(NOW - timedelta(minutes=5), "search", 3),
        _row(NOW - timedelta(minutes=5), "vehicles", 1),
        _row(NOW - timedelta(minutes=5), "meta", 2),
        _row(NOW - timedelta(minutes=5), "health", 60),            # system traffic: not a user series
        _row(NOW - timedelta(hours=3), "other", 1, r4=1, r5=1),     # 5xx counts as a failure anywhere
    ]
    s = activity_series(rows, 1, now=NOW)
    assert len(s["labels"]) == 25 and s["labels"][-1] == "2026-01-02T12:00:00Z"  # every hour, gaps as zero
    last = -1
    assert s["predictions"][last] == 6 and s["searches"][last] == 4 and s["form_loads"][last] == 2
    assert s["rejected"][last] == 1 and s["failed"][last] == 0
    assert s["failed"][s["labels"].index("2026-01-02T09:00:00Z")] == 1
    assert s["rejected"][s["labels"].index("2026-01-02T09:00:00Z")] == 0  # 4xx on "other" is not user input
    assert s["typical_ms"][last] == round((10 * 4 + 20 * 2) / 6, 1) and s["slowest_ms"][last] == 50.0
    assert s["typical_ms"][0] is None and s["predictions"][0] == 0
    assert activity_series([], 30, now=NOW)["labels"][-1] == "2026-01-02T00:00:00Z"  # 30 d: one point per day
    assert len(activity_series([], 30, now=NOW)["labels"]) == 31
    week = activity_series([_row(NOW - timedelta(hours=1), "predict", 3)], 7, now=NOW)  # 7 d: 6-hour periods
    assert week["unit"] == "6 hours" and week["labels"][-1] == "2026-01-02T12:00:00Z"
    assert week["labels"][-2] == "2026-01-02T06:00:00Z" and len(week["labels"]) == 29
    assert week["predictions"][-2] == 3  # 11:30 falls in the 06:00-12:00 period


def _data(errors=(), misses=(), flags=(), n=0, mae=None):
    return {"errors": list(errors), "search_misses": list(misses), "input_mix": {"drift_flags": list(flags)},
            "accuracy": {"n": n, "mae": mae, "rmse": None, "threshold_mae": 0.617, "threshold_rmse": 0.888}}


def test_summarize_all_good():
    rows = [_row(NOW, "predict", 10, r4=1, p50=12.0, p95=40.0), _row(NOW, "health", 99)]
    s = summarize(rows, _data(n=40, mae=0.4))
    assert s["totals"]["predictions"] == 10 and s["totals"]["health_checks"] == 99
    assert s["totals"]["rejected"] == 1 and s["rejected_share"] == pytest.approx(0.1)
    assert s["typical_ms"] == 12.0 and s["slowest_ms"] == 40.0
    checks = {c["key"]: c for c in s["checks"]}
    assert checks["failures"]["status"] == "good" and checks["accuracy"]["status"] == "good"
    assert checks["drift"]["status"] == "good"
    assert s["overall"] == "good" and "working normally" in s["headline"]


def test_summarize_flags_problems_in_plain_words():
    rows = [_row(NOW, "predict", 10, r5=2)]
    s = summarize(rows, _data(flags=["fuel_type:E"], n=40, mae=0.7))
    checks = {c["key"]: c for c in s["checks"]}
    assert checks["failures"]["status"] == "critical" and "2" in checks["failures"]["value"]
    assert checks["accuracy"]["status"] == "warning"
    assert checks["drift"]["status"] == "warning" and "Fuel type" in checks["drift"]["note"]
    assert s["overall"] == "critical" and "attention" in s["headline"].lower()


def test_summarize_without_data_is_neutral():
    s = summarize([], _data())
    checks = {c["key"]: c for c in s["checks"]}
    assert checks["accuracy"]["status"] == "neutral" and checks["failures"]["status"] == "good"
    assert s["typical_ms"] is None and s["rejected_share"] is None
    assert s["overall"] == "good"


def test_summarize_few_accuracy_rows_are_marked_rough():
    checks = {c["key"]: c for c in summarize([], _data(n=3, mae=0.2))["checks"]}
    assert checks["accuracy"]["status"] == "good" and "only 3" in checks["accuracy"]["note"]


@pytest.mark.parametrize("code,expected", [
    ("model_year:out_of_range:2027", "Model year 2027 is outside the years the model knows"),
    ("model_year:out_of_range:other", "Model year is outside the years the model knows"),
    ("make:unknown_category", "Make is not a value the model knows"),
    ("cylinders:int_type", "Cylinders must be a whole number"),
    ("engine_size_l:finite_number", "Engine size must be a real number"),
    ("body:extra_forbidden", "The request had a field the API does not accept"),
    ("q:query_length", "Search text was too short or too long"),
    ("not_found", "Someone opened an address that does not exist"),
    ("too_large", "The request was too large"),
    ("fuel_type:something_new", "Fuel type: something new"),
])
def test_describe_error(code, expected):
    assert describe_error(code) == expected


def test_logout_shown_behind_access(admin_client):
    r = admin_client.get("/internal/dashboard", headers={"cf-access-authenticated-user-email": "ana@example.com"})
    assert 'href="/cdn-cgi/access/logout"' in r.text and "Log out" in r.text
    assert "ana@example.com" in r.text


def test_logout_hidden_without_access(admin_client):
    r = admin_client.get("/internal/dashboard")
    assert "/cdn-cgi/access/logout" not in r.text


def test_signed_in_email_is_escaped(admin_client):
    r = admin_client.get("/internal/dashboard", headers={"cf-access-authenticated-user-email": "<b>x</b>@e.com"})
    assert "<b>x</b>" not in r.text and "&lt;b&gt;x&lt;/b&gt;" in r.text


def test_logout_also_on_unavailable_page(fake_models_dir, monkeypatch):
    import app.routes.internal as internal

    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN)
    with TestClient(create_app(s), headers={"host": ADMIN}) as c:
        c.app.state.recorder.engine = object()  # any engine: the patched query below fails first
        monkeypatch.setattr(internal, "fetch_dashboard", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
        r = c.get("/internal/dashboard", headers={"cf-access-authenticated-user-email": "ana@example.com"})
    assert "Database unavailable" in r.text and "/cdn-cgi/access/logout" in r.text


def test_accuracy_and_mix_ignore_other_model_versions(seeded, sqlite_recorder, client):
    before = seeded(1)
    a = client.app.state.search.rows[0]
    old = _pred(None, a.vehicle_id, a.official_fuel + 5.0, fuel_type="D", make="Hummer")
    old["model_version"] = "v0"
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(insert(prediction_log), [old])
    after = seeded(1)
    assert after["accuracy"] == before["accuracy"]
    assert after["input_mix"]["fuel_type"] == before["input_mix"]["fuel_type"]


def test_search_miss_total_counts_every_miss(seeded, sqlite_recorder):
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(insert(search_miss), [
            {"created_at": _now(), "normalized_query": f"q{i}", "best_score": 1.0} for i in range(30)
        ])
    d = seeded(1)
    assert len(d["search_misses"]) == 20 and d["search_miss_total"] == 36  # 6 seeded + 30
    checks = {c["key"]: c for c in summarize([], d)["checks"]}
    assert checks["misses"]["value"] == "36"


def test_query_parameter_codes_are_told_apart(admin_client):
    admin_client.get("/vehicles", params={"model": "X", "year": 2020})
    admin_client.post("/predict", json={})
    codes = admin_client.app.state.metrics.snapshot()["routes"]
    assert "query.make:missing" in codes["vehicles"]["error_codes"]
    assert "make:missing" in codes["predict"]["error_codes"]
    assert describe_error("query.make:missing") == "Make was missing (in a search or car lookup)"
    assert describe_error("query.q:query_length") == "Search text was too short or too long"


def test_unknown_car_lookup_has_its_own_code(admin_client):
    r = admin_client.get("/vehicles", params={"make": "Toyota", "model": "Corola", "year": 2020})
    assert r.status_code == 404 and r.json()["detail"][0]["type"] == "not_found"  # contract unchanged
    codes = admin_client.app.state.metrics.snapshot()["routes"]["vehicles"]["error_codes"]
    assert codes == {"vehicle_not_found": 1}
    assert describe_error("vehicle_not_found") == "Someone looked up a car name that does not exist"


def test_flagged_makes_are_always_shown(seeded, sqlite_recorder, client):
    index = client.app.state.search
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(prediction_log.delete())
        conn.execute(insert(prediction_log), [_pred(index, make=f"TOP{i}") for i in range(12)] * 5)
    mix = seeded(1)["input_mix"]
    flagged = [f.split(":", 1)[1] for f in mix["drift_flags"] if f.startswith("make:")]
    assert flagged, "the fake training makes should drift against TOP0..TOP11"
    assert all(m in mix["make"] for m in flagged)


def test_no_logged_predictions_shows_no_mix(seeded, sqlite_recorder):
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(prediction_log.delete())
    mix = seeded(1)["input_mix"]
    assert all(mix[f] == {} for f in ("fuel_type", "make", "vehicle_class", "model_year"))


def test_first_chart_point_is_a_whole_period(sqlite_recorder, client):
    from app.dashboard import fetch_dashboard
    # A row at the start of the oldest daily bucket must be included, not cut off by "now - 30 days".
    now = _now()
    start = (now - timedelta(days=30)).replace(hour=0, minute=0, second=0, microsecond=0)
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(insert(request_metrics), [{
            "minute": start + timedelta(minutes=1), "route": "predict", "count": 9, "status_2xx": 9,
            "status_4xx": 0, "status_5xx": 0, "p50_ms": 1.0, "p95_ms": 1.0, "error_codes": None,
            "db_write_failures": 0}])
    d = fetch_dashboard(sqlite_recorder.engine, 30, client.app.state.search, client.app.state.bundle.card)
    series = activity_series(d["traffic"], 30)
    assert series["predictions"][0] == 9
