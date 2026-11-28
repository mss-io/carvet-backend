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
    assert routes["other"]["status_4xx"] == 2  # the 413 never reached the router
    assert routes["other"]["error_codes"] == {"not_found": 1, "too_large": 1}
    assert routes["other"]["count"] == 2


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
    assert set(line) == {"ts", "request_id", "route", "status", "latency_ms", "model_version"}
    assert (line["request_id"], line["route"], line["status"]) == ("abc", "predict", 200)
    assert valid["make"] not in out[-1] and "secret-ua" not in out[-1]


def test_log_request_id_fallback(client, capsys):
    client.get("/health")
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert len(line["request_id"]) == 32


def test_logging_not_duplicated(fake_models_dir, capsys):
    s = Settings(models_dir=fake_models_dir, db_url="")
    for _ in range(3):
        create_app(s)
    with TestClient(create_app(s)) as c:
        c.get("/health")
    assert len(capsys.readouterr().out.strip().splitlines()) == 1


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
                return False  # skipped while the DB is down: these rows are lost
            return super().write_metrics(rows) or True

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
