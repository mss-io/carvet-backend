"""Vehicle dataset loading and typo-tolerant name search (spec sections 6.3, 6.4 step 7, 8).

Fuzzy matching lives only here. /vehicles and /predict stay exact.
"""

import csv
import hashlib
import io
import math
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from pydantic import ValidationError
from rapidfuzz import fuzz, process

from app.model_store import AllowedValues, ModelIntegrityError
from app.search_aliases import apply_aliases
from app.validation import PredictRequest, check_inputs

MIN_SCORE = 70.0
MAX_LIMIT = 10

COLUMNS = [
    "vehicle_id", "Model year", "Make", "Model", "Vehicle class", "Engine size (L)",
    "Cylinders", "Transmission", "Fuel type", "Combined (L/100 km)", "CO2 emissions (g/km)",
]
_STRIP = re.compile(r"[-/._']")


@dataclass(frozen=True)
class VehicleRow:
    vehicle_id: int
    model: str
    model_year: int
    make: str
    vehicle_class: str
    engine_size_l: float
    cylinders: int
    transmission: str
    fuel_type: str
    official_fuel: float
    official_co2: float

    def inputs(self) -> dict:
        return {
            "model_year": self.model_year,
            "make": self.make,
            "vehicle_class": self.vehicle_class,
            "engine_size_l": self.engine_size_l,
            "cylinders": self.cylinders,
            "transmission": self.transmission,
            "fuel_type": self.fuel_type,
        }

    def to_api(self) -> dict:
        return {
            "vehicle_id": self.vehicle_id,
            "model_year": self.model_year,
            "make": self.make,
            "model": self.model,
            **{k: v for k, v in self.inputs().items() if k not in ("model_year", "make")},
            "official": {"fuel_l_100km": self.official_fuel, "co2_g_km": round(self.official_co2)},
        }


def _parse_row(raw: dict[str, str]) -> VehicleRow:
    return VehicleRow(
        vehicle_id=int(raw["vehicle_id"]),
        model=raw["Model"],
        model_year=int(raw["Model year"]),
        make=raw["Make"],
        vehicle_class=raw["Vehicle class"],
        engine_size_l=float(raw["Engine size (L)"]),
        cylinders=int(raw["Cylinders"]),
        transmission=raw["Transmission"],
        fuel_type=raw["Fuel type"],
        official_fuel=float(raw["Combined (L/100 km)"]),
        official_co2=float(raw["CO2 emissions (g/km)"]),
    )


def load_vehicles(path: Path, expected_sha256: str) -> list[VehicleRow]:
    """Read the file once, hash those bytes, and parse the same buffer."""
    try:
        data = path.read_bytes()
    except OSError as e:
        raise ModelIntegrityError(f"cannot read vehicles file {path.name}: {e}") from e
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected_sha256:
        raise ModelIntegrityError(f"sha256 mismatch for {path.name}: {actual} != card {expected_sha256}")
    try:
        reader = csv.DictReader(io.StringIO(data.decode("utf-8"), newline=""), strict=True)
        if reader.fieldnames != COLUMNS:
            raise ModelIntegrityError(f"vehicles file columns {reader.fieldnames} != {COLUMNS}")
        rows = []
        for line, raw in enumerate(reader, start=2):
            if None in raw or None in raw.values():
                raise ModelIntegrityError(f"vehicles file line {line}: wrong number of fields")
            try:
                rows.append(_parse_row(raw))
            except ValueError as e:
                raise ModelIntegrityError(f"vehicles file line {line}: {e}") from e
    except (UnicodeDecodeError, csv.Error) as e:
        raise ModelIntegrityError(f"vehicles file {path.name} is not valid CSV: {e}") from e
    ids = [r.vehicle_id for r in rows]
    if len(set(ids)) != len(ids):
        raise ModelIntegrityError("vehicles file has duplicate vehicle_id values")
    return rows


def validate_vehicle_rows(rows: list[VehicleRow], allowed: AllowedValues) -> None:
    """Every row must pass the exact validator /predict uses."""
    for row in rows:
        try:
            req = PredictRequest(**row.inputs())
        except ValidationError as e:
            raise ModelIntegrityError(f"vehicle row {row.vehicle_id}: {e}") from e
        errors = check_inputs(req, allowed)
        if errors:
            raise ModelIntegrityError(
                f"vehicle row {row.vehicle_id}: " + "; ".join(e.msg for e in errors)
            )
        if not row.model.strip():
            raise ModelIntegrityError(f"vehicle row {row.vehicle_id}: empty model name")
        if not all(math.isfinite(v) and v > 0 for v in (row.official_fuel, row.official_co2)):
            raise ModelIntegrityError(f"vehicle row {row.vehicle_id}: official values must be finite and > 0")


def normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return " ".join(_STRIP.sub("", stripped).split())


def compact(text: str) -> str:
    return normalize(text).replace(" ", "")


@dataclass
class NameHit:
    make: str
    model: str
    score: float
    years: list[int]


@dataclass
class _Entry:
    make: str
    model: str
    years: list[int]
    rows: list[VehicleRow]


class SearchIndex:
    # Forms scored per entry: make+model, model, and their compact forms (spec section 8).
    _FORMS = 4

    def __init__(self, rows: list[VehicleRow]) -> None:
        self.rows = sorted(rows, key=lambda r: r.vehicle_id)
        self._by_id = {r.vehicle_id: r for r in self.rows}
        grouped: dict[tuple[str, str], list[VehicleRow]] = {}
        for r in self.rows:
            grouped.setdefault((r.make, r.model), []).append(r)
        self._entries = [
            _Entry(make, model, sorted({r.model_year for r in group}), group)
            for (make, model), group in grouped.items()
        ]
        self._by_name = {(e.make, e.model): e for e in self._entries}
        self._choices: list[str] = []
        for e in self._entries:
            full = f"{e.make} {e.model}"
            self._choices += [normalize(full), normalize(e.model), compact(full), compact(e.model)]

    def search(
        self, q: str, year: int | None = None, make: str | None = None, limit: int = MAX_LIMIT
    ) -> tuple[list[NameHit], float | None]:
        """Return (hits at or above MIN_SCORE, best score seen even if below it)."""
        query = normalize(apply_aliases(normalize(q)))
        candidates = [
            i for i, e in enumerate(self._entries)
            if (make is None or e.make == make) and (year is None or year in e.years)
        ]
        if not query or not candidates:
            return [], None
        queries = [query, query.replace(" ", "")]
        matrix = process.cdist(queries, self._choices, scorer=fuzz.WRatio, dtype=np.float32, workers=1)
        per_entry = matrix.max(axis=0).reshape(len(self._entries), self._FORMS).max(axis=1)
        scored = [(float(per_entry[i]), self._entries[i]) for i in candidates]
        best = max(s for s, _ in scored)
        scored = [(s, e) for s, e in scored if s >= MIN_SCORE]
        scored.sort(key=lambda se: (-se[0], -se[1].years[-1], se[1].make, se[1].model))
        hits = [NameHit(e.make, e.model, round(s, 1), list(e.years)) for s, e in scored[:limit]]
        return hits, round(best, 1)

    def variants(self, make: str, model: str, year: int) -> list[VehicleRow] | None:
        entry = self._by_name.get((make, model))
        if entry is None:
            return None
        return [r for r in entry.rows if r.model_year == year]

    def get(self, vehicle_id: int) -> VehicleRow | None:
        return self._by_id.get(vehicle_id)
