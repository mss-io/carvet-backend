import logging

import pytest
from fastapi import FastAPI

from app.prom import PromMetrics, normalize_error_code
from app.recording import NullRecorder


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
