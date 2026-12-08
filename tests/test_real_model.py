import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.model_store import sha256_file

MODEL_DIR = "models/v1"
REFERENCE_SHA = "f18867f934473c3e598a9054683072e82acd0aa99c425de389bef4e99b059d65"

TOYOTA = {
    "model_year": 2026,
    "make": "Toyota",
    "vehicle_class": "Sport utility vehicle: Small",
    "engine_size_l": 2.5,
    "cylinders": 4,
    "transmission": "AV",
    "fuel_type": "X",
}


@pytest.fixture(scope="module")
def real_client():
    with TestClient(create_app(Settings(db_url=""))) as c:
        yield c


def test_reference_prediction(real_client):
    r = real_client.post("/predict", json=TOYOTA).json()
    assert (r["fuel_l_100km"], r["co2_g_km"]) == (5.83, 134)


def test_golden(real_client):
    b = real_client.app.state.bundle
    g = pd.read_csv(f"{MODEL_DIR}/golden_v1.csv")
    preds = b.pipeline.predict(g[b.card.features])
    assert np.max(np.abs(preds - g["prediction"])) <= 1e-6


def test_card_pins(real_client):
    card = real_client.app.state.bundle.card
    assert sha256_file(Settings().models_dir / "v1" / card.model_file) == card.sha256
    assert card.equivalence_check.reference_sha256 == REFERENCE_SHA
    assert card.equivalence_check.allclose is True
    assert card.equivalence_check.note is None


def test_category_sizes(real_client):
    allowed = real_client.app.state.bundle.allowed
    sizes = {k: len(v) for k, v in allowed.categories.items()}
    assert sizes == {"make": 56, "vehicle_class": 17, "transmission": 30, "fuel_type": 5}
    assert tuple(allowed.numeric["model_year"]) == (1995.0, 2026.0)


@pytest.mark.parametrize(
    "q,make,model_contains",
    [
        ("toyta rav4", "Toyota", "RAV4"),
        ("hundai", "Hyundai", ""),
        ("f150", "Ford", "F-150"),
        ("crv", "Honda", "CR-V"),
        ("chevy silverado", "Chevrolet", "Silverado"),
        ("vw golf", "Volkswagen", "Golf"),
    ],
)
def test_real_typos(real_client, q, make, model_contains):
    res = real_client.get("/search", params={"q": q}).json()["results"]
    assert any(h["make"] == make and model_contains in h["model"] for h in res[:3])


@pytest.mark.parametrize(
    "q",
    ["asdfasdgf", "xyz123", "zzzzzz", "123456", "notacarname", "asdf zxcv", "foo bar baz", "xyz 123", "asdf z asdf"],
)
def test_real_gibberish_returns_empty_and_records_miss(real_client, q):
    recorded = []
    orig = real_client.app.state.recorder.record_search_miss
    real_client.app.state.recorder.record_search_miss = lambda query, best: recorded.append((query, best))
    try:
        r = real_client.get("/search", params={"q": q})
    finally:
        real_client.app.state.recorder.record_search_miss = orig
    assert r.status_code == 200
    assert r.json()["results"] == []
    assert len(recorded) == 1
    assert recorded[0][0] == q
    assert recorded[0][1] is not None and recorded[0][1] < 70.0


@pytest.mark.parametrize(
    "q,make,model",
    [
        ("toyta", "Toyota", ""),
        ("camry", "Toyota", "Camry"),
        ("rav4", "Toyota", "RAV4"),
        ("civic", "Honda", "Civic"),
        ("nissan z", "Nissan", "Z"),
        ("ats", "Cadillac", "ATS"),
        ("gs f", "Lexus", "GS F"),
        ("gt", "Ford", "GT"),
        ("323", "Mazda", "323"),
        ("toyota camry 2024", "Toyota", "Camry"),
        ("toyota camry hybrid 2024", "Toyota", "Camry Hybrid"),
        ("ford f150 lariat", "Ford", "F-150"),
        ("ford f150 4x4 2024", "Ford", "F-150 4X4"),
    ],
)
def test_real_valid_and_short_queries(real_client, q, make, model):
    res = real_client.get("/search", params={"q": q}).json()["results"]
    assert res
    assert res[0]["make"] == make
    if model:
        assert res[0]["model"] == model


def _hummer_row():
    v = pd.read_csv(f"{MODEL_DIR}/carvet_vehicles_v1.csv")
    row = v[v["Make"] == "Hummer"].iloc[0]
    return {
        "model_year": int(row["Model year"]),
        "make": "Hummer",
        "vehicle_class": row["Vehicle class"],
        "engine_size_l": float(row["Engine size (L)"]),
        "cylinders": int(row["Cylinders"]),
        "transmission": row["Transmission"],
        "fuel_type": row["Fuel type"],
    }


@pytest.mark.parametrize(
    "change,code",
    [
        ({"fuel_type": "N"}, ("fuel_type", "low_data")),
        (None, ("make", "low_data")),
        ({"fuel_type": "E"}, ("fuel_type", "note")),
    ],
)
def test_real_warnings(real_client, change, code):
    body = _hummer_row() if change is None else {**TOYOTA, **change}
    r = real_client.post("/predict", json=body)
    assert r.status_code == 200, r.text
    assert code in [(w["field"], w["code"]) for w in r.json()["warnings"]]


def test_real_client_does_not_start_metrics_server(real_client):
    assert real_client.app.state.metrics_server is None


def test_real_model_info_sha256_matches_disk(real_client):
    from pathlib import Path
    from app.version import APP_VERSION

    bundle = real_client.app.state.bundle
    disk_sha256 = sha256_file(Path(MODEL_DIR) / bundle.card.model_file)
    assert len(disk_sha256) == 64
    assert all(c in "0123456789abcdef" for c in disk_sha256)
    reg = real_client.app.state.prom.registry
    assert (
        reg.get_sample_value(
            "carvet_model_info",
            {
                "app_version": APP_VERSION,
                "model_version": bundle.card.version,
                "sha256": disk_sha256,
            },
        )
        == 1.0
    )


def test_real_model_422_golden_bytes(real_client):
    from pathlib import Path

    fixtures_dir = Path("tests/fixtures")
    r_make = real_client.post("/predict", json={**TOYOTA, "make": "toyota"})
    assert r_make.status_code == 422
    assert r_make.content == (fixtures_dir / "422_unknown_make.json").read_bytes()

    r_year = real_client.post("/predict", json={**TOYOTA, "model_year": 1950})
    assert r_year.status_code == 422
    assert r_year.content == (fixtures_dir / "422_model_year_out_of_range.json").read_bytes()


def test_real_model_prediction_and_input_metrics():
    from pathlib import Path

    fixtures_dir = Path("tests/fixtures")
    with TestClient(create_app(Settings(db_url="", metrics_port=0))) as c:
        reg = c.app.state.prom.registry

        r_ok = c.post("/predict", json=TOYOTA)
        assert r_ok.status_code == 200
        assert r_ok.json()["fuel_l_100km"] == 5.83
        for col in ("Make", "Vehicle class", "Transmission", "Fuel type"):
            assert reg.get_sample_value("carvet_unknown_category_total", {"field": col}) == 0.0
        for col in ("Model year", "Engine size (L)", "Cylinders"):
            assert reg.get_sample_value("carvet_input_out_of_range_total", {"field": col}) == 0.0
        assert (
            reg.get_sample_value(
                "carvet_prediction_l_per_100km_count",
                {"fuel_type": "X", "model_version": "v1"},
            )
            == 1.0
        )
        assert (
            reg.get_sample_value(
                "carvet_prediction_l_per_100km_bucket",
                {"fuel_type": "X", "model_version": "v1", "le": "5.0"},
            )
            == 0.0
        )
        assert (
            reg.get_sample_value(
                "carvet_prediction_l_per_100km_bucket",
                {"fuel_type": "X", "model_version": "v1", "le": "6.0"},
            )
            == 1.0
        )

        r_make = c.post("/predict", json={**TOYOTA, "make": "toyota"})
        assert r_make.status_code == 422
        assert r_make.content == (fixtures_dir / "422_unknown_make.json").read_bytes()
        assert reg.get_sample_value("carvet_unknown_category_total", {"field": "Make"}) == 1.0

        r_year = c.post("/predict", json={**TOYOTA, "model_year": 1950})
        assert r_year.status_code == 422
        assert r_year.content == (fixtures_dir / "422_model_year_out_of_range.json").read_bytes()
        assert reg.get_sample_value("carvet_input_out_of_range_total", {"field": "Model year"}) == 1.0
