import shutil

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import DbRecorder, metadata
from app.main import create_app
from app.recording import NullRecorder
from tests.fake_models import build_fake_models


@pytest.fixture(scope="session")
def _fake_models_cache(tmp_path_factory):
    return build_fake_models(tmp_path_factory.mktemp("fake_models_cache"))


@pytest.fixture
def fake_models_dir(_fake_models_cache, tmp_path):
    return shutil.copytree(_fake_models_cache, tmp_path / "models")


@pytest.fixture(scope="session", autouse=True)
def _disable_metrics_port_in_tests():
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CARVET_METRICS_PORT", "0")
        yield


@pytest.fixture
def settings(fake_models_dir):
    return Settings(models_dir=fake_models_dir, db_url="", metrics_port=0)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


@pytest.fixture
def bundle(client):
    return client.app.state.bundle


@pytest.fixture
def valid(bundle):
    return bundle.card.reference.input.model_dump()


@pytest.fixture
def capture_recorder(client):
    class Capture(NullRecorder):
        def __init__(self):
            self.records = []
            self.misses = []

        def record_prediction(self, rec):
            self.records.append(rec)

        def record_search_miss(self, query, best_score):
            self.misses.append((query, best_score))

    rec = Capture()
    client.app.state.recorder = rec
    return rec.records


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def sqlite_recorder():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    metadata.create_all(engine)
    rec = DbRecorder(engine)
    yield rec
    rec.close()
