"""Vehicle dataset loading and typo-tolerant name search (spec sections 6.3, 6.4 step 7, 8).

Fuzzy matching lives only here. /vehicles and /predict stay exact.
"""

import csv
import hashlib
import io
import math
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import numpy as np
from pydantic import ValidationError
from rapidfuzz import fuzz, process

from app.model_store import AllowedValues, ModelIntegrityError
from app.search_aliases import apply_aliases
from app.validation import PredictRequest, check_inputs

MIN_SCORE = 70.0
MAX_LIMIT = 10
MAX_QUERY = 50  # cap on the prepared (normalized, aliased) query; NFKD can expand text
CACHE_SIZE = 1024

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


def prepare_query(q: str) -> str:
    """Normalize, apply aliases, normalize the alias output, and truncate to MAX_QUERY.

    Truncation rather than rejection: the raw length already passed the 2-50 check, and a
    user typing a 50-character name that NFKD-expands should still get an answer. The
    first MAX_QUERY characters carry all the matching signal for names in this dataset.
    """
    return normalize(apply_aliases(normalize(q)))[:MAX_QUERY].rstrip()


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
    _TOKEN_SET_BASE = 0.90
    _TOKEN_SET_SPAN = 0.05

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
        self._choice_lens = np.array([len(c) for c in self._choices], dtype=np.int32)
        self._is_full_spaced = np.tile([True, False, False, False], len(self._entries))
        self._by_make: dict[str, list[int]] = {}
        self._by_year: dict[int, set[int]] = {}
        for i, e in enumerate(self._entries):
            self._by_make.setdefault(e.make, []).append(i)
            for y in e.years:
                self._by_year.setdefault(y, set()).add(i)
        # Bounded per-instance cache; values are immutable tuples and copied on the way out.
        self._cached = lru_cache(maxsize=CACHE_SIZE)(self._search_prepared)
        self.cache_info = self._cached.cache_info

    def search(
        self, q: str, year: int | None = None, make: str | None = None, limit: int = MAX_LIMIT
    ) -> tuple[list[NameHit], float | None]:
        """Raw query in; see search_prepared."""
        return self.search_prepared(prepare_query(q), year=year, make=make, limit=limit)

    def search_prepared(
        self, query: str, year: int | None = None, make: str | None = None, limit: int = MAX_LIMIT
    ) -> tuple[list[NameHit], float | None]:
        """Return (hits at or above MIN_SCORE, best score seen even if below it).

        ``query`` must come from prepare_query, so it is already normalized and bounded.
        """
        if (make is not None and make not in self._by_make) or (year is not None and year not in self._by_year):
            return [], None  # unknown filter values never reach (or grow) the cache
        hits, best = self._cached(query[:MAX_QUERY], year, make, limit)
        return [NameHit(h.make, h.model, h.score, list(h.years)) for h in hits], best

    def _candidates(self, year: int | None, make: str | None) -> list[int] | None:
        """Entry indices passing the filters, or None meaning all entries."""
        if year is None and make is None:
            return None
        found: Sequence[int] = self._by_make[make] if make is not None else range(len(self._entries))
        if year is not None:
            in_year = self._by_year.get(year, set())
            found = [i for i in found if i in in_year]
        return list(found)

    def _score_choices(
        self,
        queries: list[str],
        choices: list[str],
        choice_lens: np.ndarray,
        is_full_spaced: np.ndarray,
    ) -> np.ndarray:
        """Score queries asymmetrically so short candidates cannot slide inside longer queries."""
        matrix = np.zeros((len(queries), len(choices)), dtype=np.float32)
        for qi, q in enumerate(queries):
            qlen = len(q)
            ge = np.flatnonzero(choice_lens >= qlen)
            if len(ge):
                matrix[qi, ge] = process.cdist(
                    [q], [choices[i] for i in ge], scorer=fuzz.WRatio, dtype=np.float32, workers=1
                )[0]
            shorter = choice_lens < qlen
            if qi == 0:
                lt_full = np.flatnonzero(shorter & is_full_spaced)
                if len(lt_full):
                    weights = self._TOKEN_SET_BASE + self._TOKEN_SET_SPAN * (choice_lens[lt_full] / qlen)
                    matrix[qi, lt_full] = (
                        process.cdist(
                            [q],
                            [choices[i] for i in lt_full],
                            scorer=fuzz.token_set_ratio,
                            dtype=np.float32,
                            workers=1,
                        )[0]
                        * weights
                    )
                lt_other = np.flatnonzero(shorter & ~is_full_spaced)
            else:
                lt_other = np.flatnonzero(shorter)
            if len(lt_other):
                matrix[qi, lt_other] = process.cdist(
                    [q], [choices[i] for i in lt_other], scorer=fuzz.ratio, dtype=np.float32, workers=1
                )[0]
        return matrix

    def _search_prepared(
        self, query: str, year: int | None, make: str | None, limit: int
    ) -> tuple[tuple[NameHit, ...], float | None]:
        candidates = self._candidates(year, make)
        if not query or candidates == []:
            return (), None
        if candidates is None:
            candidates = list(range(len(self._entries)))
            choices = self._choices
            choice_lens = self._choice_lens
            is_full_spaced = self._is_full_spaced
        else:  # score only the filtered subset
            n = self._FORMS
            choices = [c for i in candidates for c in self._choices[i * n:(i + 1) * n]]
            choice_lens = np.concatenate([self._choice_lens[i * n:(i + 1) * n] for i in candidates])
            is_full_spaced = np.tile([True, False, False, False], len(candidates))
        queries = [query, query.replace(" ", "")]
        matrix = self._score_choices(queries, choices, choice_lens, is_full_spaced)
        per_entry = matrix.max(axis=0).reshape(len(candidates), self._FORMS).max(axis=1)
        scored = [(float(s), self._entries[i]) for s, i in zip(per_entry, candidates, strict=True)]
        best = max(s for s, _ in scored)
        scored = [(s, e) for s, e in scored if s >= MIN_SCORE]
        scored.sort(key=lambda se: (-se[0], -se[1].years[-1], se[1].make, se[1].model))
        hits = tuple(NameHit(e.make, e.model, round(s, 1), list(e.years)) for s, e in scored[:limit])
        return hits, round(best, 1)

    def variants(self, make: str, model: str, year: int) -> list[VehicleRow] | None:
        entry = self._by_name.get((make, model))
        if entry is None:
            return None
        return [r for r in entry.rows if r.model_year == year]

    def get(self, vehicle_id: int) -> VehicleRow | None:
        return self._by_id.get(vehicle_id)
