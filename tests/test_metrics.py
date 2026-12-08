import json
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app import main as app_main
from app.config import Settings
from app.db import MetricsRow
from app.main import create_app
from app.metrics import Metrics, flush_once
from app.recording import NullRecorder

ADMIN = "carvet-admin.test"


@pytest.fixture
def admin_client(fake_models_dir):
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN)
    with TestClient(create_app(s), headers={"host": ADMIN}) as c:
        yield c


def test_metrics_percentiles():
    m = Metrics()
    for i in range(1, 101):
        m.observe("predict", 200, float(i), [])
    r = m.snapshot()["routes"]["predict"]
    assert r["p50_ms"] == pytest.approx(50.5, abs=1)
    assert r["p95_ms"] == pytest.approx(95.05, abs=1)


def test_drain_completed_minutes_only():
    m = Metrics()
    m.observe("predict", 200, 5.0, [], now=datetime(2026, 1, 1, 10, 0, 30, tzinfo=UTC))
    m.observe("predict", 422, 7.0, ["x"], now=datetime(2026, 1, 1, 10, 1, 10, tzinfo=UTC))
    rows = m.drain_completed_minutes(datetime(2026, 1, 1, 10, 1, 20, tzinfo=UTC))
    assert [(r.minute.minute, r.route, r.count) for r in rows] == [(0, "predict", 1)]
    assert m.drain_completed_minutes(datetime(2026, 1, 1, 10, 1, 20, tzinfo=UTC)) == []
    later = m.drain_completed_minutes(datetime(2026, 1, 1, 10, 2, 0, tzinfo=UTC))
    assert later[0].status_4xx == 1 and later[0].error_codes == {"x": 1}


def test_stats_after_requests(admin_client, valid):
    admin_client.post("/predict", json=valid)
    admin_client.post("/predict", json=valid)
    admin_client.post("/predict", json={**valid, "model_year": 2027})
    body = admin_client.get("/internal/stats").json()
    s = body["routes"]["predict"]
    assert (s["count"], s["status_2xx"], s["status_4xx"]) == (3, 2, 1)
    assert s["error_codes"] == {"model_year:out_of_range:2027": 1}
    assert "since" in body


def test_unmatched_oversized_and_unhandled_are_counted(admin_client, valid):
    admin_client.get("/nope")
    admin_client.post("/predict", content=b"x" * 5000, headers={"content-type": "application/json"})
    routes = admin_client.get("/internal/stats").json()["routes"]
    assert routes["other"] == {**routes["other"], "count": 1, "status_4xx": 1, "error_codes": {"not_found": 1}}
    # The 413 never reached the router; it still counts under the route its path names.
    assert routes["predict"]["status_4xx"] == 1 and routes["predict"]["error_codes"] == {"too_large": 1}


def test_unhandled_exception_counted_as_500(fake_models_dir):
    app = create_app(Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN))

    @app.get("/boom")
    def boom():
        raise RuntimeError("x")

    with TestClient(app, headers={"host": ADMIN}, raise_server_exceptions=False) as c:
        assert c.get("/boom").status_code == 500
        s = c.get("/internal/stats").json()["routes"]["other"]
    assert s["status_5xx"] == 1 and s["error_codes"] == {"internal_error": 1}


@pytest.mark.parametrize("admin_host,host", [("carvet-admin.test", "api.test"), ("", "carvet-admin.test")])
def test_internal_hidden(fake_models_dir, admin_host, host):
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=admin_host)
    with TestClient(create_app(s), headers={"host": host}) as c:
        r = c.get("/internal/stats")
    assert r.status_code == 404
    assert r.json()["detail"][0]["type"] == "not_found"


def test_admin_root_redirects_to_dashboard(admin_client):
    r = admin_client.get("/", follow_redirects=False)
    assert r.status_code == 307
    assert r.headers["location"] == "/internal/dashboard"
    assert admin_client.get("/").status_code == 200  # following it lands on the dashboard page


@pytest.mark.parametrize("admin_host,host", [("carvet-admin.test", "api.test"), ("", "carvet-admin.test")])
def test_root_is_404_on_other_hosts(fake_models_dir, admin_host, host):
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=admin_host)
    with TestClient(create_app(s), headers={"host": host}) as c:
        r = c.get("/", follow_redirects=False)
    assert r.status_code == 404
    assert r.json()["detail"][0]["type"] == "not_found"


def test_root_not_in_openapi(admin_client):
    assert "/" not in admin_client.get("/openapi.json").json()["paths"]


def test_internal_host_with_port_and_not_in_openapi(admin_client):
    assert admin_client.get("/internal/stats", headers={"host": f"{ADMIN}:8000"}).status_code == 200
    assert not any(p.startswith("/internal") for p in admin_client.get("/openapi.json").json()["paths"])


def test_log_line(client, valid, capsys):
    client.post("/predict", json=valid, headers={"cf-ray": "abc", "user-agent": "secret-ua"})
    out = capsys.readouterr().out.strip().splitlines()
    line = json.loads(out[-1])
    assert set(line) == {"ts", "level", "request_id", "route", "status", "latency_ms", "model_version"}
    assert (line["level"], line["request_id"], line["route"], line["status"]) == ("info", "abc", "predict", 200)
    assert valid["make"] not in out[-1] and "secret-ua" not in out[-1]


def test_log_request_id_fallback(client, capsys):
    client.get("/meta")
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert len(line["request_id"]) == 32


def test_logging_not_duplicated(fake_models_dir, capsys):
    s = Settings(models_dir=fake_models_dir, db_url="")
    for _ in range(3):
        create_app(s)
    with TestClient(create_app(s)) as c:
        c.get("/meta")
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


def test_health_silent_at_default_info_and_logged_at_debug(fake_models_dir, capsys):
    with TestClient(create_app(Settings(models_dir=fake_models_dir, db_url=""))) as c:
        assert c.get("/health").status_code == 200
    assert capsys.readouterr().out.strip() == ""

    with TestClient(create_app(Settings(models_dir=fake_models_dir, db_url="", log_level="DEBUG"))) as c:
        assert c.get("/health").status_code == 200
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    line = json.loads(lines[0])
    assert (line["level"], line["route"], line["status"]) == ("debug", "health", 200)


def test_log_level_warning_on_422_predict(client, valid, capsys):
    r = client.post("/predict", json={**valid, "make": "toyota"})
    assert r.status_code == 422
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    line = json.loads(lines[0])
    assert (line["level"], line["route"], line["status"]) == ("warning", "predict", 422)


def test_log_level_error_on_5xx_via_test_route(fake_models_dir, capsys):
    app = create_app(Settings(models_dir=fake_models_dir, db_url=""))

    @app.get("/test-5xx")
    def test_5xx():
        raise RuntimeError("forced 5xx")

    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/test-5xx")
    assert r.status_code == 500
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    line = json.loads(lines[0])
    assert (line["level"], line["status"]) == ("error", 500)


def test_production_app_has_no_5xx_test_route(fake_models_dir):
    app = create_app(Settings(models_dir=fake_models_dir, db_url=""))
    paths = {getattr(r, "path", None) for r in app.routes}
    assert "/test-5xx" not in paths
    assert "/boom" not in paths


def test_health_5xx_logs_error_not_suppressed(client, capsys):
    scope = {
        "type": "http",
        "path": "/health",
        "headers": [],
        "app": client.app,
        "state": {"error_codes": ["internal_error"]},
    }
    app_main.MetricsMiddleware._record(scope, 500, 1.2)
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    line = json.loads(lines[0])
    assert (line["level"], line["route"], line["status"]) == ("error", "health", 500)


def test_uvicorn_access_disabled_and_error_enabled_and_dockerfile_flag(fake_models_dir, caplog):
    import logging
    from pathlib import Path

    create_app(Settings(models_dir=fake_models_dir, db_url=""))
    uv_access = logging.getLogger("uvicorn.access")
    assert uv_access.disabled is True
    assert uv_access.propagate is False
    with caplog.at_level(logging.INFO, logger="uvicorn.access"):
        uv_access.info('10.244.0.1:12345 - "GET /health HTTP/1.1" 200 OK')
    assert not caplog.records

    uv_error = logging.getLogger("uvicorn.error")
    assert uv_error.disabled is False
    assert uv_error.getEffectiveLevel() <= logging.INFO

    dockerfile = Path("Dockerfile").read_text()
    assert "--no-access-log" in dockerfile


def test_prom_observe_failure_logs_warning_and_still_emits_access_log(client, capsys, caplog):
    import logging

    def boom(*args, **kwargs):
        raise RuntimeError("prom observe boom")

    client.app.state.prom.observe = boom
    with caplog.at_level(logging.WARNING, logger="carvet.prom"):
        r = client.get("/meta")
    assert r.status_code == 200
    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING and "prom observe boom" in rec.getMessage()]
    assert warnings
    assert any("RuntimeError" in rec.getMessage() for rec in warnings)
    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    line = json.loads(lines[0])
    assert (line["level"], line["route"], line["status"]) == ("info", "meta", 200)


class FakeRecorder(NullRecorder):
    def __init__(self, failures=0):
        self.failures = failures
        self.rows: list[MetricsRow] = []
        self.purges: list[int] = []

    def write_metrics(self, rows):
        self.rows.extend(rows)

    def purge_older_than(self, days):
        self.purges.append(days)
        return 0

    @property
    def status(self):
        return "ok"


@pytest.mark.anyio
async def test_flush_once_writes_rows(client):
    app = client.app
    rec = FakeRecorder(failures=3)
    app.state.recorder = rec
    t0 = datetime(2026, 1, 1, 10, 0, 5, tzinfo=UTC)
    app.state.metrics.observe("predict", 200, 4.0, [], now=t0)
    app.state.metrics.observe("health", 200, 1.0, [], now=t0)
    await flush_once(app, datetime(2026, 1, 1, 10, 1, 0, tzinfo=UTC))
    assert {r.route: r.db_write_failures for r in rec.rows} == {"predict": 0, "health": 3}
    await flush_once(app, datetime(2026, 1, 1, 10, 2, 0, tzinfo=UTC))
    assert len(rec.rows) == 2  # each minute handed out once


@pytest.mark.anyio
async def test_flush_once_swallows_recorder_errors(client):
    class Boom(FakeRecorder):
        def write_metrics(self, rows):
            raise RuntimeError("db")

    client.app.state.recorder = Boom()
    client.app.state.metrics.observe("predict", 200, 1.0, [], now=datetime(2026, 1, 1, tzinfo=UTC))
    await flush_once(client.app, datetime(2026, 1, 1, 0, 5, tzinfo=UTC))


def test_lifespan_loop_flushes_and_purges(fake_models_dir, monkeypatch):
    import time

    import app.metrics as metrics_mod

    rec = FakeRecorder()
    monkeypatch.setattr(app_main, "make_recorder", lambda url: rec)
    monkeypatch.setattr(metrics_mod, "FLUSH_INTERVAL_S", 0.05)
    app = create_app(Settings(models_dir=fake_models_dir, db_url=""))
    with TestClient(app):
        app.state.metrics.observe("predict", 200, 1.0, [], now=datetime(2020, 1, 1, tzinfo=UTC))
        deadline = time.time() + 5
        while not rec.rows and time.time() < deadline:
            time.sleep(0.02)
    assert rec.purges == [365]
    assert [r.route for r in rec.rows] == ["predict"]


def test_no_loop_when_disabled(client):
    assert client.app.state.recorder.status == "disabled"


def test_disabled_db_keeps_minute_buckets_bounded(client):
    m = client.app.state.metrics
    assert m.discard_completed is True
    for minute in range(30):
        for route in ("predict", "health"):
            m.observe(route, 200, 1.0, [], now=datetime(2026, 1, 1, 10, minute, 5, tzinfo=UTC))
    assert len({k[0] for k in m._minutes}) <= 2
    assert m.snapshot()["routes"]["predict"]["count"] == 30


def test_internal_gated_before_routing(fake_models_dir):
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN)
    with TestClient(create_app(s), headers={"host": "api.test"}) as c:
        for r in (c.post("/internal/stats"), c.get("/internal/stats/"), c.get("/internal/nothing")):
            assert r.status_code == 404
            assert r.json()["detail"][0]["type"] == "not_found"
    with TestClient(create_app(s)) as c:
        assert c.get("/internal/stats", headers={"host": ADMIN.upper()}).status_code == 200


def test_latency_excludes_background_db_write(client, valid):
    import time

    class SlowRecorder(NullRecorder):
        def record_prediction(self, rec):
            time.sleep(0.3)

    client.app.state.recorder = SlowRecorder()
    t0 = time.perf_counter()
    assert client.post("/predict", json=valid).status_code == 200
    assert time.perf_counter() - t0 >= 0.3  # the request call itself waited for the task
    p95 = client.app.state.metrics.snapshot()["routes"]["predict"]["p95_ms"]
    assert p95 < 150


def test_error_after_response_sent_keeps_its_status(fake_models_dir):
    from fastapi.responses import StreamingResponse

    app = create_app(Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN))

    @app.get("/stream")
    def stream():
        def body():
            yield b"ok"
            raise RuntimeError("late")
        return StreamingResponse(body())

    with TestClient(app, headers={"host": ADMIN}, raise_server_exceptions=False) as c:
        try:
            c.get("/stream")
        except Exception:
            pass  # the client may see a broken stream; what matters is what we record
        s = c.get("/internal/stats").json()["routes"]["other"]
    assert s["status_5xx"] == 0 and s["status_2xx"] == 1


@pytest.mark.parametrize("method", ["post", "put", "delete"])
def test_root_other_methods_are_404_on_other_hosts(fake_models_dir, method):
    s = Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN)
    with TestClient(create_app(s), headers={"host": "api.test"}) as c:
        r = getattr(c, method)("/")
    assert r.status_code == 404 and r.json()["detail"][0]["type"] == "not_found"
    assert "allow" not in {k.lower() for k in r.headers}


@pytest.mark.anyio
async def test_failure_count_waits_for_a_successful_write(client):
    class Flaky(FakeRecorder):
        def __init__(self):
            super().__init__(failures=5)
            self.ok = False

        def write_metrics(self, rows):
            if not self.ok:
                return list(rows)  # skipped while the DB is down: these rows are lost
            super().write_metrics(rows)
            return []

    app = client.app
    rec = Flaky()
    app.state.recorder = rec
    app.state.metrics.observe("health", 200, 1.0, [], now=datetime(2026, 1, 1, 10, 0, 5, tzinfo=UTC))
    await flush_once(app, datetime(2026, 1, 1, 10, 1, tzinfo=UTC))
    rec.ok = True
    app.state.metrics.observe("health", 200, 1.0, [], now=datetime(2026, 1, 1, 10, 1, 5, tzinfo=UTC))
    await flush_once(app, datetime(2026, 1, 1, 10, 2, tzinfo=UTC))
    assert [r.db_write_failures for r in rec.rows] == [5]  # not lost with the dropped batch


def test_shutdown_flushes_the_buckets_still_in_memory(fake_models_dir, monkeypatch):
    import app.metrics as metrics_mod

    rec = FakeRecorder()
    monkeypatch.setattr(app_main, "make_recorder", lambda url: rec)
    monkeypatch.setattr(metrics_mod, "FLUSH_INTERVAL_S", 3600)  # the loop never gets to flush
    app = create_app(Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN))
    with TestClient(app, headers={"host": ADMIN}) as c:
        c.get("/health")
        c.post("/predict", json={})
    assert {"health", "predict"} <= {r.route for r in rec.rows}


def test_minute_seen_again_after_it_was_drained_goes_to_the_next_minute():
    # The wall clock stepped back after 10:00 was flushed: never hand out (10:00, route) twice.
    m = Metrics()
    m.observe("predict", 200, 1.0, [], now=datetime(2026, 1, 1, 10, 0, 30, tzinfo=UTC))
    assert len(m.drain_completed_minutes(datetime(2026, 1, 1, 10, 1, tzinfo=UTC))) == 1
    m.observe("predict", 200, 1.0, [], now=datetime(2026, 1, 1, 10, 0, 50, tzinfo=UTC))  # clock went back
    rows = m.drain_completed_minutes(datetime(2026, 1, 1, 10, 2, tzinfo=UTC))
    assert [(r.minute.minute, r.count) for r in rows] == [(1, 1)]


def test_stats_say_percentiles_cover_recent_requests(admin_client):
    admin_client.get("/health")
    s = admin_client.get("/internal/stats").json()
    assert "10000" in s["latency_note"].replace(",", "")


def test_too_large_body_counts_under_its_route(admin_client):
    r = admin_client.post("/predict", content=b'{"x":"' + b"a" * 3000 + b'"}', headers={"content-type": "application/json"})
    assert r.status_code == 413
    routes = admin_client.get("/internal/stats").json()["routes"]
    assert routes["predict"]["status_4xx"] == 1 and routes["predict"]["error_codes"] == {"too_large": 1}


def test_request_counts_in_the_minute_it_was_answered(fake_models_dir, monkeypatch):
    import time as time_mod

    from fastapi import BackgroundTasks

    stamps = []
    real = Metrics.observe

    def spy(self, route, status, latency_ms, codes, now=None):
        stamps.append((route, now))
        return real(self, route, status, latency_ms, codes, now=now)

    monkeypatch.setattr(Metrics, "observe", spy)
    app = create_app(Settings(models_dir=fake_models_dir, db_url="", admin_host=ADMIN))

    @app.get("/slowbg")
    def slowbg(background_tasks: BackgroundTasks):
        background_tasks.add_task(time_mod.sleep, 0.3)  # stands in for a slow DB write
        return {}

    with TestClient(app, headers={"host": ADMIN}) as c:
        before = datetime.now(UTC)
        c.get("/slowbg")
    stamp = [n for r, n in stamps if r == "other"][-1]
    assert stamp is not None and (stamp - before).total_seconds() < 0.25  # answered, not after the task


@pytest.mark.anyio
async def test_purge_is_retried_while_the_db_is_down(client, monkeypatch):
    import asyncio
    import app.metrics as metrics_mod

    class DownThenUp(FakeRecorder):
        def __init__(self):
            super().__init__()
            self.down = True

        @property
        def status(self):
            return "down" if self.down else "ok"

    rec = DownThenUp()
    client.app.state.recorder = rec
    monkeypatch.setattr(metrics_mod, "FLUSH_INTERVAL_S", 0.01)
    task = asyncio.create_task(metrics_mod.flush_loop(client.app))
    await asyncio.sleep(0.05)
    assert rec.purges == []  # not attempted against a DB that is down
    rec.down = False
    await asyncio.sleep(0.05)
    task.cancel()
    assert rec.purges == [365]  # ran as soon as the DB was back, not a day later


def test_wrong_method_keeps_the_allow_header(admin_client):
    r = admin_client.post("/health")
    assert r.status_code == 405 and r.json()["detail"][0]["type"] == "method_not_allowed"
    assert "GET" in r.headers.get("allow", "")


@pytest.mark.anyio
async def test_failed_purge_is_retried_next_tick(client, monkeypatch):
    import asyncio
    import app.metrics as metrics_mod

    class FailsOnce(FakeRecorder):
        def purge_older_than(self, days):
            self.purges.append(days)
            if len(self.purges) == 1:
                self.failures += 1  # what DbRecorder does when its purge fails
            return 0

        @property
        def status(self):
            return "ok"

    rec = FailsOnce()
    client.app.state.recorder = rec
    monkeypatch.setattr(metrics_mod, "FLUSH_INTERVAL_S", 0.01)
    task = asyncio.create_task(metrics_mod.flush_loop(client.app))
    await asyncio.sleep(0.08)
    task.cancel()
    assert rec.purges[:2] == [365, 365] and len(rec.purges) == 2  # retried once, then done for the day


def test_null_recorder_writes_report_nothing_dropped():
    from app.recording import NullRecorder
    assert NullRecorder().write_metrics([object()]) == []
