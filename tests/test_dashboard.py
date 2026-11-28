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
    assert any(c.startswith("days:") for c in codes) and not any(c.startswith("body:") for c in codes)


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
    assert len(mix["make"]) == 10
    assert len(mix["fuel_type"]) >= 1 and "2020-2024" in mix["model_year"]
    # every make is ~8% logged vs 0% training: not drifting; make one huge and one rare drifting
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(prediction_log.delete())
        conn.execute(insert(prediction_log), [_pred(index, make=f"TOP{i}") for i in range(10)] * 5
                     + [_pred(index, make="Toyota")] * 40)
    mix = seeded(1)["input_mix"]
    assert len(mix["make"]) == 10
    assert "make:Toyota" in mix["drift_flags"]


@pytest.mark.parametrize("target", ["bucket_traffic", "route_totals", "route_series"])
def test_dashboard_helper_failure_is_not_500(admin_client_db, monkeypatch, target):
    import app.routes.internal as internal

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(internal, target, boom)
    r = admin_client_db.get("/internal/dashboard")
    assert r.status_code == 200 and "Database unavailable" in r.text
