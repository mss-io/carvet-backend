import logging
import socket
import urllib.request

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.model_store import sha256_file
from app.prom import PromMetrics, normalize_error_code
from app.recording import NullRecorder
from app.version import APP_VERSION


def test_normalize_error_code():
    assert normalize_error_code("model_year:out_of_range:2027") == "model_year:out_of_range"
    assert normalize_error_code("model_year:out_of_range:other") == "model_year:out_of_range"
    assert normalize_error_code("model_year:out_of_range") == "model_year:out_of_range"
    assert normalize_error_code("make:unknown") == "make:unknown"


def test_prom_observe_counts_latency_and_duplicates():
    app = FastAPI()
    app.state.recorder = NullRecorder()
    prom = PromMetrics(app)

    prom.observe(
        "predict",
        422,
        125.0,
        ["make:unknown", "make:unknown", "model_year:out_of_range:2027", "model_year:out_of_range:other"],
    )

    reg = prom.registry
    assert reg.get_sample_value("carvet_http_requests_total", {"route": "predict", "status": "422"}) == 1.0
    assert reg.get_sample_value("carvet_http_request_duration_seconds_count", {"route": "predict"}) == 1.0
    assert reg.get_sample_value("carvet_http_request_duration_seconds_sum", {"route": "predict"}) == pytest.approx(0.125)
    assert reg.get_sample_value("carvet_http_request_duration_seconds_bucket", {"route": "predict", "le": "0.1"}) == 0.0
    assert reg.get_sample_value("carvet_http_request_duration_seconds_bucket", {"route": "predict", "le": "0.25"}) == 1.0
    assert reg.get_sample_value("carvet_http_request_duration_seconds_bucket", {"route": "predict", "le": "5.0"}) == 1.0
    assert reg.get_sample_value("carvet_errors_total", {"route": "predict", "code": "make:unknown"}) == 2.0
    assert reg.get_sample_value("carvet_errors_total", {"route": "predict", "code": "model_year:out_of_range"}) == 2.0


def test_no_created_series():
    app = FastAPI()
    app.state.recorder = NullRecorder()
    prom = PromMetrics(app)
    prom.observe("health", 200, 1.5, ["not_found"])

    sample_names = [s.name for fam in prom.registry.collect() for s in fam.samples]
    assert not any(name.endswith("_created") for name in sample_names)


def test_state_collector_pre_lifespan_and_null_recorder():
    app = FastAPI()
    app.state.recorder = NullRecorder()
    prom = PromMetrics(app)
    reg = prom.registry

    assert reg.get_sample_value("carvet_db_up") == 0.0
    assert reg.get_sample_value("carvet_db_enabled") == 0.0

    samples = {s.name: s.value for fam in reg.collect() for s in fam.samples}
    assert "carvet_db_write_failures_total" in samples
    assert samples["carvet_db_write_failures_total"] == 0.0
    assert "carvet_model_info" not in samples
    assert "carvet_search_rows" not in samples
    assert "python_info" in samples


def test_state_collector_db_recorder_ok_down_and_failures(sqlite_recorder):
    app = FastAPI()
    app.state.recorder = sqlite_recorder
    prom = PromMetrics(app)
    reg = prom.registry

    assert reg.get_sample_value("carvet_db_up") == 1.0
    assert reg.get_sample_value("carvet_db_enabled") == 1.0
    assert reg.get_sample_value("carvet_db_write_failures_total") == 0.0

    sqlite_recorder._mark_down()
    sqlite_recorder.failures = 3

    assert reg.get_sample_value("carvet_db_up") == 0.0
    assert reg.get_sample_value("carvet_db_enabled") == 1.0
    assert reg.get_sample_value("carvet_db_write_failures_total") == 3.0


def test_state_collector_never_raises(caplog):
    class BrokenRecorder:
        @property
        def status(self):
            raise RuntimeError("boom")

    app = FastAPI()
    app.state.recorder = BrokenRecorder()
    prom = PromMetrics(app)

    with caplog.at_level(logging.ERROR, logger="carvet.prom"):
        families = list(prom.registry.collect())

    assert families
    assert any("boom" in r.getMessage() or r.exc_info for r in caplog.records)


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_http_requests_histogram_and_errors(client, valid):
    assert client.get("/health").status_code == 200
    assert client.post("/predict", json=valid).status_code == 200
    assert client.post("/predict", json={**valid, "make": "NoSuchMake"}).status_code == 422
    assert client.get("/nope").status_code == 404

    reg = client.app.state.prom.registry
    assert reg.get_sample_value("carvet_http_requests_total", {"route": "health", "status": "200"}) == 1.0
    assert reg.get_sample_value("carvet_http_requests_total", {"route": "predict", "status": "200"}) == 1.0
    assert reg.get_sample_value("carvet_http_requests_total", {"route": "predict", "status": "422"}) == 1.0
    assert reg.get_sample_value("carvet_http_requests_total", {"route": "other", "status": "404"}) == 1.0

    assert reg.get_sample_value("carvet_http_request_duration_seconds_count", {"route": "health"}) == 1.0
    assert reg.get_sample_value("carvet_http_request_duration_seconds_count", {"route": "predict"}) == 2.0
    assert reg.get_sample_value("carvet_http_request_duration_seconds_count", {"route": "other"}) == 1.0

    assert reg.get_sample_value("carvet_errors_total", {"route": "predict", "code": "make:unknown_category"}) == 1.0
    assert reg.get_sample_value("carvet_errors_total", {"route": "other", "code": "not_found"}) == 1.0


def test_db_disabled_and_info_metrics_with_real_null_recorder(client, bundle):
    assert isinstance(client.app.state.recorder, NullRecorder)
    reg = client.app.state.prom.registry

    assert reg.get_sample_value("carvet_db_up") == 0.0
    assert reg.get_sample_value("carvet_db_enabled") == 0.0
    samples = {s.name: s.value for fam in reg.collect() for s in fam.samples}
    assert "carvet_db_write_failures_total" in samples
    assert samples["carvet_db_write_failures_total"] == 0.0

    expected_sha256 = sha256_file(bundle.version_dir / bundle.card.model_file)
    assert len(expected_sha256) == 64
    assert (
        reg.get_sample_value(
            "carvet_model_info",
            {
                "app_version": APP_VERSION,
                "model_version": bundle.card.version,
                "sha256": expected_sha256,
            },
        )
        == 1.0
    )
    assert reg.get_sample_value("carvet_search_rows") == float(len(client.app.state.search.rows))


def test_out_of_range_model_years_collapse_to_single_series(client, valid):
    assert client.post("/predict", json={**valid, "model_year": 2027}).status_code == 422
    assert client.post("/predict", json={**valid, "model_year": 1800}).status_code == 422

    reg = client.app.state.prom.registry
    assert (
        reg.get_sample_value(
            "carvet_errors_total",
            {"route": "predict", "code": "model_year:out_of_range"},
        )
        == 2.0
    )
    out_of_range_codes = [
        s.labels["code"]
        for fam in reg.collect()
        if fam.name == "carvet_errors"
        for s in fam.samples
        if s.name == "carvet_errors_total" and s.labels.get("code", "").startswith("model_year:out_of_range")
    ]
    assert out_of_range_codes == ["model_year:out_of_range"]


def test_main_app_metrics_route_returns_404(client):
    assert client.get("/metrics").status_code == 404
    assert (
        client.app.state.prom.registry.get_sample_value(
            "carvet_http_requests_total", {"route": "other", "status": "404"}
        )
        == 1.0
    )


def test_metrics_port_zero_starts_no_server(client):
    assert client.app.state.metrics_server is None
    assert client.app.state.metrics_thread is None


def test_real_port_serves_metrics_and_releases_port_on_shutdown(fake_models_dir):
    bound_port: int | None = None
    body: str | None = None

    for _ in range(3):
        port = _pick_free_port()
        app = create_app(Settings(models_dir=fake_models_dir, db_url="", metrics_port=port))
        with TestClient(app) as c:
            if c.app.state.metrics_server is None:
                continue
            bound_port = port
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:
                assert resp.status == 200
                body = resp.read().decode("utf-8")
            break

    assert bound_port is not None, "metrics server failed to bind after 3 attempts"
    assert body is not None
    assert "carvet_model_info" in body
    assert "python_info" in body
    for line in body.splitlines():
        if line and not line.startswith("#"):
            metric_token = line.split("{", 1)[0].split(" ", 1)[0]
            assert not metric_token.endswith("_created"), f"unexpected _created series: {line}"

    # After TestClient exits, the port must be released and bindable again.
    # SO_REUSEADDR avoids false EADDRINUSE from the client connection's TIME_WAIT state,
    # while still failing if a listening server were still bound to the port.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", bound_port))
        s.listen()


def test_port_already_taken_logs_error_and_keeps_serving(fake_models_dir, caplog):
    holder = socket.socket()
    holder.bind(("0.0.0.0", 0))
    holder.listen()
    port = holder.getsockname()[1]
    try:
        app = create_app(Settings(models_dir=fake_models_dir, db_url="", metrics_port=port))
        with caplog.at_level(logging.ERROR, logger="carvet.prom"):
            with TestClient(app) as c:
                assert c.get("/health").status_code == 200
                assert c.app.state.metrics_server is None
        assert any(str(port) in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)
    finally:
        holder.close()


def test_prom_observe_failure_does_not_break_request_or_stats(client):
    def boom(*args, **kwargs):
        raise RuntimeError("prom boom")

    client.app.state.prom.observe = boom
    assert client.get("/health").status_code == 200
    assert client.app.state.metrics.snapshot()["routes"]["health"]["count"] == 1


def test_metrics_server_shutdown_failure_still_closes_recorder(fake_models_dir, caplog):
    class BrokenServer:
        def shutdown(self):
            raise RuntimeError("shutdown boom")

        def server_close(self):
            pass

    closed: list[bool] = []
    real_server = None
    real_thread = None
    started = False

    try:
        with caplog.at_level(logging.ERROR, logger="carvet.prom"):
            for _ in range(3):
                port = _pick_free_port()
                app = create_app(Settings(models_dir=fake_models_dir, db_url="", metrics_port=port))
                with TestClient(app) as c:
                    if c.app.state.metrics_server is None:
                        continue
                    started = True
                    real_server = c.app.state.metrics_server
                    real_thread = c.app.state.metrics_thread
                    c.app.state.metrics_server = BrokenServer()
                    c.app.state.recorder.close = lambda: closed.append(True)
                assert app.state.metrics_server is None
                assert app.state.metrics_thread is None
                break
    finally:
        if real_server is not None:
            real_server.shutdown()
            real_server.server_close()
        if real_thread is not None:
            real_thread.join(timeout=5)

    assert started, "metrics server failed to bind after 3 attempts"
    assert closed == [True]
    assert any(
        r.levelno == logging.ERROR and "metrics server shutdown failed" in r.getMessage()
        for r in caplog.records
    )


def test_bad_input_counters_initialized_to_zero_at_startup(client):
    reg = client.app.state.prom.registry
    for col in ("Make", "Vehicle class", "Transmission", "Fuel type"):
        assert reg.get_sample_value("carvet_unknown_category_total", {"field": col}) == 0.0
    for col in ("Model year", "Engine size (L)", "Cylinders"):
        assert reg.get_sample_value("carvet_input_out_of_range_total", {"field": col}) == 0.0


def test_observe_input_errors_classifies_by_type_dedupes_and_skips_unknown_fields(caplog):
    from app.validation import FieldError

    app = FastAPI()
    app.state.recorder = NullRecorder()
    prom = PromMetrics(app)

    errors = [
        FieldError("make", "unknown_category", "Unknown make"),
        FieldError("make", "unknown_category", "Duplicate unknown make"),
        FieldError("model_year", "out_of_range", "Out of range"),
        FieldError("model_year", "out_of_range", "Duplicate out of range"),
        # Other kinds must increment neither counter even when field or message looks similar.
        FieldError("make", "missing", "Unknown make out of range"),
        FieldError("model_year", "int_type", "Model year out of range"),
        FieldError("cylinders", "future_check", "Unknown category"),
        # Unmapped field must be skipped with warning, never used as a label value.
        FieldError("mystery_field", "unknown_category", "Unknown mystery"),
        FieldError("mystery_num", "out_of_range", "Mystery out of range"),
    ]

    with caplog.at_level(logging.WARNING, logger="carvet.prom"):
        prom.observe_input_errors(errors)

    reg = prom.registry
    assert reg.get_sample_value("carvet_unknown_category_total", {"field": "Make"}) == 1.0
    assert reg.get_sample_value("carvet_input_out_of_range_total", {"field": "Model year"}) == 1.0
    assert reg.get_sample_value("carvet_input_out_of_range_total", {"field": "Cylinders"}) == 0.0
    assert reg.get_sample_value("carvet_unknown_category_total", {"field": "mystery_field"}) is None
    assert reg.get_sample_value("carvet_input_out_of_range_total", {"field": "mystery_num"}) is None
    assert any(r.levelno == logging.WARNING and "mystery_field" in r.getMessage() for r in caplog.records)
    assert any(r.levelno == logging.WARNING and "mystery_num" in r.getMessage() for r in caplog.records)


def test_predict_duplicate_errors_on_same_field_increment_once(client, valid, monkeypatch):
    from app.routes import predict as predict_mod
    from app.validation import FieldError

    def two_make_errors(req, allowed):
        return [
            FieldError("make", "unknown_category", "First unknown make"),
            FieldError("make", "unknown_category", "Second unknown make"),
        ]

    monkeypatch.setattr(predict_mod, "check_inputs", two_make_errors)
    r = client.post("/predict", json=valid)
    assert r.status_code == 422
    reg = client.app.state.prom.registry
    assert reg.get_sample_value("carvet_unknown_category_total", {"field": "Make"}) == 1.0


def test_predict_metrics_failure_logs_warning_without_inputs_and_continues(client, valid, caplog):
    def boom_pred(*args, **kwargs):
        raise RuntimeError("hist boom")

    def boom_err(*args, **kwargs):
        raise RuntimeError("err boom")

    client.app.state.prom.observe_prediction = boom_pred
    with caplog.at_level(logging.WARNING, logger="carvet.prom"):
        r_ok = client.post("/predict", json=valid)
    assert r_ok.status_code == 200
    pred_warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "hist boom" in r.getMessage()]
    assert pred_warnings
    assert all("RuntimeError" in r.getMessage() and valid["make"] not in r.getMessage() for r in pred_warnings)

    caplog.clear()
    client.app.state.prom.observe_input_errors = boom_err
    with caplog.at_level(logging.WARNING, logger="carvet.prom"):
        r_bad = client.post("/predict", json={**valid, "make": "NoSuchMake"})
    assert r_bad.status_code == 422
    err_warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "err boom" in r.getMessage()]
    assert err_warnings
    assert all("RuntimeError" in r.getMessage() and "NoSuchMake" not in r.getMessage() for r in err_warnings)
