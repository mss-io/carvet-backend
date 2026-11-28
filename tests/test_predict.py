import json
from datetime import UTC

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


def test_predict_ok(client, bundle, valid):
    r = client.post("/predict", json=valid)
    assert r.status_code == 200
    raw = bundle.predict_fuel(valid)
    assert r.json() == {
        "fuel_l_100km": round(raw, 2),
        "co2_g_km": round(raw * 23.02),
        "model_version": "v1",
        "warnings": [],
    }


def test_vehicle_id_accepted(client, valid):
    assert client.post("/predict", json={**valid, "vehicle_id": 5}).status_code == 200


@pytest.mark.parametrize(
    "field,value,etype,hint",
    [
        ("make", "toyota", "unknown_category", "Toyota"),
        ("make", " Toyota", "unknown_category", "Toyota"),
        ("make", "Tesla", "unknown_category", None),
        ("fuel_type", "Q", "unknown_category", None),
        ("model_year", 2027, "out_of_range", None),
        ("model_year", 1994, "out_of_range", None),
        ("model_year", "2026", "int_type", None),
        ("cylinders", 7.5, "int_type", None),
        ("cylinders", True, "int_type", None),
        ("engine_size_l", 99.0, "out_of_range", None),
        ("engine_size_l", "2.5", "float_type", None),
    ],
)
def test_predict_rejects(client, valid, field, value, etype, hint):
    r = client.post("/predict", json={**valid, field: value})
    assert r.status_code == 422
    d = r.json()["detail"][0]
    assert d["loc"] == ["body", field] and d["type"] == etype
    if hint:
        assert d["ctx"]["hint"] == hint and f"Did you mean '{hint}'?" in d["msg"]
    else:
        assert "hint" not in d.get("ctx", {})


def test_unknown_make_message_without_hint(client, valid):
    d = client.post("/predict", json={**valid, "make": "Tesla"}).json()["detail"][0]
    assert d["msg"] == "Unknown make 'Tesla'." and "ctx" not in d


def test_int_engine_size_accepted(client, valid):
    assert client.post("/predict", json={**valid, "engine_size_l": 3}).status_code == 200


def test_multiple_errors_reported(client, valid):
    r = client.post("/predict", json={**valid, "make": "Tesla", "model_year": 2027})
    assert {tuple(d["loc"]) for d in r.json()["detail"]} == {("body", "make"), ("body", "model_year")}


def test_error_codes_recorded(settings, valid):
    app = create_app(settings)
    seen = []

    @app.middleware("http")
    async def spy(request, call_next):
        response = await call_next(request)
        seen.append(getattr(request.state, "error_codes", None))
        return response

    with TestClient(app) as c:
        c.post("/predict", json={**valid, "model_year": 2027, "make": "x"})
    assert seen[-1] == ["model_year:out_of_range:2027", "make:unknown_category"]


def _codes_for(settings, **kwargs):
    app = create_app(settings)
    seen = []

    @app.middleware("http")
    async def spy(request, call_next):
        response = await call_next(request)
        seen.append(getattr(request.state, "error_codes", None))
        return response

    with TestClient(app) as c:
        c.post("/predict", **kwargs)
    return seen[-1]


def test_error_codes_for_extra_key_are_fixed(settings, valid):
    assert _codes_for(settings, json={**valid, "x" * 500: 1}) == ["body:extra_forbidden"]


def test_error_codes_for_invalid_json_are_fixed(settings):
    codes = _codes_for(
        settings, content=b'{"make": ', headers={"content-type": "application/json"}
    )
    assert codes == ["body:json_invalid"]


def test_extra_field_rejected(client, valid):
    r = client.post("/predict", json={**valid, "color": "red"})
    assert r.status_code == 422
    d = r.json()["detail"][0]
    assert d["type"] == "extra_forbidden" and d["loc"] == ["body", "color"]


def test_nan_rejected(client, valid):
    raw = json.dumps({**valid, "engine_size_l": float("nan")})
    assert "NaN" in raw
    r = client.post("/predict", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 422
    d = r.json()["detail"][0]
    assert d["loc"] == ["body", "engine_size_l"] and d["type"] == "finite_number"


def test_body_too_large(client, valid):
    body = json.dumps({**valid, "pad": "x" * 3000})
    r = client.post("/predict", content=body, headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert r.json()["detail"][0]["type"] == "too_large"


def test_body_too_large_streamed(client, valid):
    def chunks():
        yield b'{"pad": "'
        yield b"x" * 1500
        yield b"x" * 1500
        yield b'"}'

    r = client.post("/predict", content=chunks(), headers={"content-type": "application/json"})
    assert r.status_code == 413
    assert r.json()["detail"][0]["type"] == "too_large"


def test_body_at_limit_passes_through(client):
    r = client.post("/predict", content=b"x" * 2048)
    assert r.status_code == 422  # reaches the app, rejected as invalid JSON


def test_unknown_route_shape(client):
    r = client.get("/nope")
    assert r.status_code == 404
    assert r.json()["detail"][0]["type"] == "not_found"


def test_unhandled_error_has_no_trace(settings):
    app = create_app(settings)

    @app.get("/boom")
    def boom():
        raise RuntimeError("secret detail")

    with TestClient(app, raise_server_exceptions=False) as c:
        r = c.get("/boom")
    assert r.status_code == 500
    assert r.json()["detail"][0]["type"] == "internal_error"
    assert "secret" not in r.text


@pytest.mark.parametrize(
    "change,expected",
    [
        ({"fuel_type": "N"}, [("fuel_type", "low_data")]),
        ({"make": "Hummer"}, [("make", "low_data")]),
        ({"fuel_type": "E"}, [("fuel_type", "note")]),
        ({}, []),
    ],
)
def test_warnings(client, valid, change, expected):
    r = client.post("/predict", json={**valid, **change})
    assert r.status_code == 200
    assert [(w["field"], w["code"]) for w in r.json()["warnings"]] == expected


def test_low_data_message(client, valid):
    w = client.post("/predict", json={**valid, "make": "Hummer"}).json()["warnings"][0]
    assert w["msg"] == "Only 3 training vehicles with make 'Hummer'."


def test_prediction_recorded_after_response(client, bundle, valid, capture_recorder):
    r = client.post("/predict", json={**valid, "make": "Hummer", "fuel_type": "E"})
    assert r.status_code == 200
    (rec,) = capture_recorder
    inputs = {**valid, "make": "Hummer", "fuel_type": "E"}
    raw = bundle.predict_fuel(inputs)
    assert rec.fuel_pred == raw
    assert rec.co2_pred == bundle.co2_for(raw, "E")
    assert rec.warning_codes == "make:low_data,fuel_type:note"
    assert rec.latency_ms > 0
    assert rec.vehicle_id is None
    assert rec.created_at.tzinfo is UTC
    assert rec.model_version == "v1" and rec.make == "Hummer"


def test_no_warning_codes_is_none(client, valid, capture_recorder):
    client.post("/predict", json=valid)
    assert capture_recorder[0].warning_codes is None


def test_rejected_input_not_recorded(client, valid, capture_recorder):
    client.post("/predict", json={**valid, "make": "Tesla"})
    assert capture_recorder == []


def test_far_out_year_code_is_bounded(client, valid):
    r = client.post("/predict", json={**valid, "model_year": 99999999})
    assert r.status_code == 422
    codes = client.app.state.metrics.snapshot()["routes"]["predict"]["error_codes"]
    assert codes == {"model_year:out_of_range:other": 1}
