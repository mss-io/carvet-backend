from importlib.metadata import PackageNotFoundError
import tomllib

from app.version import APP_VERSION, PYPROJECT_PATH, load_app_version


def test_meta(client, bundle):
    m = client.get("/meta").json()
    assert m["version"] == APP_VERSION
    assert m["model_version"] == "v1"
    assert m["fields"]["model_year"] == {"type": "int", "min": 1995, "max": 2026}
    assert m["fields"]["make"]["values"] == list(bundle.allowed.categories["make"])
    assert m["fields"]["make"]["low_data"] == ["Hummer"] and m["fields"]["fuel_type"]["low_data"] == ["N"]
    assert m["fields"]["fuel_type"]["labels"]["X"] == "Regular gasoline"
    assert m["accuracy"]["typical_rmse"] == 0.631 and m["accuracy"]["new_vehicle_rmse"] == 0.888
    assert m["accuracy"]["summary"].startswith("Typical error 0.63 L/100 km; about 0.89")
    assert m["co2_factors"]["D"] == 26.95 and m["notes"][0]["value"] == "E"


def test_health(client, bundle):
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["version"] == APP_VERSION
    assert h["model_sha256_ok"] is True and h["db"] == "disabled"
    assert h["search_rows"] == len(client.app.state.search.rows) and h["uptime_s"] >= 0


def test_app_version_matches_pyproject():
    with PYPROJECT_PATH.open("rb") as f:
        expected = tomllib.load(f)["project"]["version"]
    assert APP_VERSION == expected


def test_load_app_version_falls_back_when_pyproject_missing(tmp_path, monkeypatch):
    missing = tmp_path / "pyproject.toml"
    monkeypatch.setattr("app.version.dist_version", lambda name: "9.9.9")
    assert load_app_version(missing) == "9.9.9"

    def _missing(_name: str) -> str:
        raise PackageNotFoundError("carvet-backend")

    monkeypatch.setattr("app.version.dist_version", _missing)
    assert load_app_version(missing) == "0.0.0"
