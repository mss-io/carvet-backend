import json
import os

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.model_store import (
    FIELD_TO_COLUMN,
    ModelBundle,
    ModelCard,
    ModelIntegrityError,
    load_bundle,
    sha256_file,
)

CARD = "carvet_fuel_v1.json"


def _rewrite_card(models_dir, mutate):
    p = models_dir / "v1" / CARD
    card = json.loads(p.read_text())
    mutate(card)
    p.write_text(json.dumps(card))


def test_load_bundle_ok(fake_models_dir):
    b = load_bundle(fake_models_dir, "v1")
    assert b.card.version == "v1"
    assert b.pipeline.named_steps["model"].get_params()["n_jobs"] == 1
    assert "Toyota" in b.allowed.categories["make"]
    assert b.allowed.numeric["model_year"] == (1995.0, 2026.0)
    assert set(b.allowed.categories) == {"make", "vehicle_class", "transmission", "fuel_type"}
    assert set(b.allowed.numeric) == {"model_year", "engine_size_l", "cylinders"}


def test_hash_checked_before_load(fake_models_dir, monkeypatch):
    p = fake_models_dir / "v1" / "carvet_fuel_v1.joblib"
    data = bytearray(p.read_bytes())
    data[100] ^= 0xFF
    p.write_bytes(data)
    monkeypatch.setattr("joblib.load", lambda *a, **k: pytest.fail("loaded before hash check"))
    with pytest.raises(ModelIntegrityError, match="sha256"):
        load_bundle(fake_models_dir, "v1")


@pytest.mark.parametrize("fname", ["carvet_vehicles_v1.csv", "golden_v1.csv"])
def test_tampered_data_file_refused(fake_models_dir, monkeypatch, fname):
    p = fake_models_dir / "v1" / fname
    p.write_bytes(p.read_bytes() + b"x")
    monkeypatch.setattr("joblib.load", lambda *a, **k: pytest.fail("loaded before hash check"))
    with pytest.raises(ModelIntegrityError, match="sha256"):
        load_bundle(fake_models_dir, "v1")


def test_wrong_library_version_refused(fake_models_dir):
    _rewrite_card(fake_models_dir, lambda c: c["libraries"].__setitem__("xgboost", "0.0.0"))
    with pytest.raises(ModelIntegrityError, match="xgboost"):
        load_bundle(fake_models_dir, "v1")


def test_wrong_python_version_refused(fake_models_dir):
    _rewrite_card(fake_models_dir, lambda c: c.__setitem__("python", "2.7"))
    with pytest.raises(ModelIntegrityError, match="python"):
        load_bundle(fake_models_dir, "v1")


def test_reference_mismatch_refused(fake_models_dir):
    _rewrite_card(fake_models_dir, lambda c: c["reference"].__setitem__("fuel_l_100km", 99.0))
    with pytest.raises(ModelIntegrityError, match="reference"):
        load_bundle(fake_models_dir, "v1")


def test_unknown_card_key_refused(fake_models_dir):
    _rewrite_card(fake_models_dir, lambda c: c.__setitem__("surprise", 1))
    with pytest.raises(ModelIntegrityError, match="card"):
        load_bundle(fake_models_dir, "v1")


def test_fallback_card_with_equivalence_note_loads(fake_models_dir):
    # The notebook's fallback (9.5) writes allclose false plus a note (spec section 15, step 3)
    note = "The re-run model did not match, so the DATA440 model file was restored and used for every export."
    _rewrite_card(
        fake_models_dir,
        lambda c: c["equivalence_check"].update({"allclose": False, "note": note}),
    )
    b = load_bundle(fake_models_dir, "v1")
    assert b.card.equivalence_check.allclose is False
    assert b.card.equivalence_check.note == note


def test_unknown_version_refused(fake_models_dir):
    with pytest.raises(ModelIntegrityError):
        load_bundle(fake_models_dir, "v9")


@pytest.mark.parametrize("version", ["../v1", "v1/..", "", "v1\x00"])
def test_bad_version_string_refused(fake_models_dir, version):
    with pytest.raises(ModelIntegrityError, match="version"):
        load_bundle(fake_models_dir, version)


def test_predict_fuel_unrounded(fake_models_dir):
    b = load_bundle(fake_models_dir, "v1")
    inputs = b.card.reference.input.model_dump()
    df = pd.DataFrame([{FIELD_TO_COLUMN[k]: v for k, v in inputs.items()}])[b.card.features]
    assert b.predict_fuel(inputs) == float(b.pipeline.predict(df)[0])


def test_co2_for_uses_card_factor(fake_models_dir):
    b = load_bundle(fake_models_dir, "v1")
    assert b.co2_for(5.0, "E") == 5.0 * 16.01


def test_fake_card_is_valid_and_hashes_match(fake_models_dir):
    d = fake_models_dir / "v1"
    card = ModelCard.model_validate_json((d / CARD).read_text())
    assert card.sha256 == sha256_file(d / card.model_file)
    assert card.vehicles_sha256 == sha256_file(d / card.vehicles_file)
    assert card.golden_sha256 == sha256_file(d / card.golden_file)
    vehicles = pd.read_csv(d / card.vehicles_file)
    assert list(vehicles.columns) == [
        "vehicle_id", "Model year", "Make", "Model", "Vehicle class", "Engine size (L)",
        "Cylinders", "Transmission", "Fuel type", "Combined (L/100 km)", "CO2 emissions (g/km)",
    ]
    assert (vehicles["Make"] == "Hummer").sum() == 3
    assert (vehicles["Fuel type"] == "N").sum() == 2
    golden = pd.read_csv(d / card.golden_file)
    assert list(golden.columns) == [*card.features, "prediction"]
    assert len(golden) == 20


def test_app_loads_bundle_on_startup(settings):
    with TestClient(create_app(settings)) as c:
        assert c.app.state.bundle.card.version == "v1"


def test_app_refuses_to_start_on_tampered_model(settings):
    p = settings.models_dir / "v1" / "carvet_fuel_v1.joblib"
    p.write_bytes(p.read_bytes() + b"x")
    with pytest.raises(ModelIntegrityError):
        with TestClient(create_app(settings)):
            pass


def test_unpickles_exactly_the_hashed_bytes(fake_models_dir, monkeypatch):
    import joblib

    p = fake_models_dir / "v1" / "carvet_fuel_v1.joblib"
    real_load = joblib.load

    def swap_then_load(source, *a, **k):
        # Simulate the file being replaced after the hash check.
        p.write_bytes(b"not the verified pickle")
        assert not isinstance(source, (str, os.PathLike)), "joblib.load got a path, not the hashed bytes"
        return real_load(source, *a, **k)

    monkeypatch.setattr("joblib.load", swap_then_load)
    b = load_bundle(fake_models_dir, "v1")
    assert b.card.version == "v1"


def test_card_must_have_a_co2_factor_for_every_fuel_type(fake_models_dir):
    _rewrite_card(fake_models_dir, lambda c: c["co2_factors"].pop(next(k for k in c["co2_factors"] if k != "X")))
    with pytest.raises(ModelIntegrityError, match="co2_factors"):
        load_bundle(fake_models_dir, "v1")


def test_card_must_have_category_counts_for_every_category(fake_models_dir):
    _rewrite_card(fake_models_dir, lambda c: c["category_counts"].pop("Transmission"))
    with pytest.raises(ModelIntegrityError, match="category_counts"):
        load_bundle(fake_models_dir, "v1")


def test_model_bundle_requires_model_sha256(fake_models_dir):
    b = load_bundle(fake_models_dir, "v1")
    with pytest.raises(TypeError, match="model_sha256"):
        ModelBundle(card=b.card, pipeline=b.pipeline, allowed=b.allowed, version_dir=b.version_dir)
