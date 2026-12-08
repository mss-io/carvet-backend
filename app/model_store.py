"""Hash-verified loading of a versioned model bundle (spec section 6).

joblib/pickle files can run arbitrary code when loaded, so every file's SHA-256
is checked against the committed model card before ``joblib.load`` is called.
Any failure raises ``ModelIntegrityError`` and startup fails closed.
"""

import hashlib
import importlib.metadata
import io
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import joblib
import pandas as pd
from pydantic import BaseModel, ConfigDict, ValidationError
from sklearn.pipeline import Pipeline

FIELD_TO_COLUMN = {
    "model_year": "Model year",
    "make": "Make",
    "vehicle_class": "Vehicle class",
    "engine_size_l": "Engine size (L)",
    "cylinders": "Cylinders",
    "transmission": "Transmission",
    "fuel_type": "Fuel type",
}
COLUMN_TO_FIELD = {column: field for field, column in FIELD_TO_COLUMN.items()}
CATEGORY_FIELDS = ("make", "vehicle_class", "transmission", "fuel_type")
NUMERIC_FIELDS = ("model_year", "engine_size_l", "cylinders")

_VERSION_RE = re.compile(r"v[0-9]+")
_CHUNK = 1024 * 1024


class ModelIntegrityError(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EquivalenceCheck(_Strict):
    reference_sha256: str
    rows: int
    allclose: bool
    note: str | None = None  # set by the notebook's fallback when allclose is false (spec section 15)


class Scores(_Strict):
    rmse: float
    mae: float
    r2: float


class HoldoutScores(Scores):
    within_1_0: float


class Metrics(_Strict):
    note: str
    cv: Scores
    test: HoldoutScores
    time_check: Scores
    test_mae_by_fuel: dict[str, float]


class Note(_Strict):
    field: str
    value: str
    msg: str


class ReferenceInput(_Strict):
    model_year: int
    make: str
    vehicle_class: str
    engine_size_l: float
    cylinders: int
    transmission: str
    fuel_type: str


class Reference(_Strict):
    input: ReferenceInput
    fuel_l_100km: float
    co2_g_km: int


class ModelCard(_Strict):
    version: str
    model_file: str
    sha256: str
    equivalence_check: EquivalenceCheck
    vehicles_file: str
    vehicles_sha256: str
    golden_file: str
    golden_sha256: str
    trained_at: str
    python: str
    libraries: dict[str, str]
    target: str
    features: list[str]
    training_rows: int
    algorithm: str
    metrics: Metrics
    co2_factors: dict[str, float]
    fuel_labels: dict[str, str]
    category_counts: dict[str, dict[str, int]]
    low_data_threshold: int
    notes: list[Note]
    reference: Reference


@dataclass(frozen=True)
class AllowedValues:
    categories: dict[str, tuple[str, ...]]
    numeric: dict[str, tuple[float, float]]


@dataclass
class ModelBundle:
    card: ModelCard
    pipeline: Pipeline
    allowed: AllowedValues
    version_dir: Path
    model_sha256: str

    def predict_fuel(self, inputs: Mapping[str, object]) -> float:
        row = {FIELD_TO_COLUMN[field]: value for field, value in inputs.items()}
        df = pd.DataFrame([row], columns=self.card.features)
        return float(self.pipeline.predict(df)[0])

    def co2_for(self, fuel: float, fuel_type: str) -> float:
        return fuel * self.card.co2_factors[fuel_type]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _version_dir(models_dir: Path, version: str) -> Path:
    if not _VERSION_RE.fullmatch(version):
        raise ModelIntegrityError(f"invalid model version {version!r}")
    return models_dir / version


def load_card(models_dir: Path, version: str) -> ModelCard:
    path = _version_dir(models_dir, version) / f"carvet_fuel_{version}.json"
    try:
        card = ModelCard.model_validate_json(path.read_bytes())
    except OSError as e:
        raise ModelIntegrityError(f"cannot read model card {path}: {e}") from e
    except ValidationError as e:
        raise ModelIntegrityError(f"invalid model card {path}: {e}") from e
    if card.version != version:
        raise ModelIntegrityError(f"model card version {card.version!r} != {version!r}")
    for name in (card.model_file, card.vehicles_file, card.golden_file):
        if Path(name).name != name or name in ("", ".", ".."):
            raise ModelIntegrityError(f"model card file name {name!r} is not a plain file name")
    return card


def check_versions(card: ModelCard) -> None:
    running = f"{sys.version_info.major}.{sys.version_info.minor}"
    if running != card.python:
        raise ModelIntegrityError(f"python {running} != card python {card.python}")
    for lib, wanted in card.libraries.items():
        try:
            installed = importlib.metadata.version(lib)
        except importlib.metadata.PackageNotFoundError:
            installed = "not installed"
        if installed != wanted:
            raise ModelIntegrityError(f"{lib} {installed} != card {lib} {wanted}")


def _check_hash(path: Path, expected: str) -> None:
    try:
        actual = sha256_file(path)
    except OSError as e:
        raise ModelIntegrityError(f"cannot read {path.name} for sha256 check: {e}") from e
    if actual != expected:
        raise ModelIntegrityError(f"sha256 mismatch for {path.name}: {actual} != card {expected}")


def _allowed_values(pipeline: Pipeline) -> AllowedValues:
    preprocess = pipeline.named_steps["preprocess"]
    _, encoder, cat_columns = next(t for t in preprocess.transformers_ if t[0] == "cat")
    _, scaler, num_columns = next(t for t in preprocess.transformers_ if t[0] == "num")
    categories = {
        COLUMN_TO_FIELD[column]: tuple(str(v) for v in values)
        for column, values in zip(cat_columns, encoder.categories_, strict=True)
    }
    numeric = {
        COLUMN_TO_FIELD[column]: (float(lo), float(hi))
        for column, lo, hi in zip(num_columns, scaler.data_min_, scaler.data_max_, strict=True)
    }
    if set(categories) != set(CATEGORY_FIELDS) or set(numeric) != set(NUMERIC_FIELDS):
        raise ModelIntegrityError("pipeline preprocess columns do not match the API fields")
    return AllowedValues(categories=categories, numeric=numeric)


def load_bundle(models_dir: Path, version: str) -> ModelBundle:
    # Steps 1-6 of spec section 6.4, in order.
    card = load_card(models_dir, version)  # 1
    check_versions(card)  # 2
    version_dir = models_dir / version
    # 3: every hash is checked before any unpickling happens. The model is read once
    # into memory and those exact bytes are hashed and unpickled, so a file swapped
    # after the check can never be loaded.
    model_path = version_dir / card.model_file
    try:
        model_bytes = model_path.read_bytes()
    except OSError as e:
        raise ModelIntegrityError(f"cannot read {card.model_file} for sha256 check: {e}") from e
    model_sha256 = hashlib.sha256(model_bytes).hexdigest()
    if model_sha256 != card.sha256:
        raise ModelIntegrityError(
            f"sha256 mismatch for {card.model_file}: {model_sha256} != card {card.sha256}"
        )
    _check_hash(version_dir / card.vehicles_file, card.vehicles_sha256)
    _check_hash(version_dir / card.golden_file, card.golden_sha256)
    try:
        pipeline = joblib.load(io.BytesIO(model_bytes))
        pipeline.named_steps["model"].set_params(n_jobs=1)  # 4
        allowed = _allowed_values(pipeline)  # 5
    except ModelIntegrityError:
        raise
    except Exception as e:
        raise ModelIntegrityError(f"model file {card.model_file} is not a usable pipeline: {e}") from e
    # Every value a request may use must be covered by the card, or a request would fail with 500.
    missing_co2 = sorted(set(allowed.categories["fuel_type"]) - set(card.co2_factors))
    if missing_co2:
        raise ModelIntegrityError(f"card co2_factors has no factor for fuel types {missing_co2}")
    missing_counts = [FIELD_TO_COLUMN[f] for f in CATEGORY_FIELDS if FIELD_TO_COLUMN[f] not in card.category_counts]
    if missing_counts:
        raise ModelIntegrityError(f"card category_counts has no counts for {missing_counts}")
    bundle = ModelBundle(
        card=card,
        pipeline=pipeline,
        allowed=allowed,
        version_dir=version_dir,
        model_sha256=model_sha256,
    )

    ref = card.reference  # 6
    fuel = bundle.predict_fuel(ref.input.model_dump())
    co2 = bundle.co2_for(fuel, ref.input.fuel_type)
    if round(fuel, 2) != ref.fuel_l_100km or round(co2) != ref.co2_g_km:
        raise ModelIntegrityError(
            f"reference check failed: got {round(fuel, 2)} / {round(co2)}, "
            f"card says {ref.fuel_l_100km} / {ref.co2_g_km}"
        )
    return bundle
