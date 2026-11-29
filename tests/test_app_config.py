import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.version import APP_VERSION


def test_docs_enabled_in_dev():
    c = TestClient(create_app(Settings(env="dev")))
    res = c.get("/openapi.json")
    assert res.status_code == 200
    assert res.json()["info"]["version"] == APP_VERSION


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
def test_docs_disabled_in_prod(path):
    c = TestClient(create_app(Settings(env="prod")))
    assert c.get(path).status_code == 404


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("CARVET_MODEL_VERSION", "v2")
    monkeypatch.setenv("CARVET_ENV", "prod")
    s = Settings()
    assert (s.model_version, s.env) == ("v2", "prod")


def test_log_level_typo_is_a_clear_settings_error():
    import pydantic
    with pytest.raises(pydantic.ValidationError, match="log_level"):
        Settings(log_level="verbose")
    assert Settings(log_level="debug").log_level == "DEBUG"
