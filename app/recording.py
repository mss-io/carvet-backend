"""Recorder interface (spec section 9). Real implementation arrives with the DB task."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol


@dataclass
class PredictionRecord:
    created_at: datetime  # timezone-aware UTC
    model_version: str
    model_year: int
    make: str
    vehicle_class: str
    engine_size_l: float
    cylinders: int
    transmission: str
    fuel_type: str
    fuel_pred: float  # unrounded
    co2_pred: float  # unrounded
    warning_codes: str | None
    latency_ms: float
    vehicle_id: int | None


class Recorder(Protocol):
    def record_prediction(self, rec: PredictionRecord) -> None: ...

    def record_search_miss(self, query: str, best_score: float | None) -> None: ...

    def write_metrics(self, rows: list) -> list:
        """Write the rows; return the ones that were NOT written (an empty list: all written)."""
        ...

    def purge_older_than(self, days: int) -> int: ...

    @property
    def status(self) -> Literal["ok", "down", "disabled"]: ...


class NullRecorder:
    def record_prediction(self, rec: PredictionRecord) -> None:
        pass

    def record_search_miss(self, query: str, best_score: float | None) -> None:
        pass

    def write_metrics(self, rows: list) -> list:
        return []

    def purge_older_than(self, days: int) -> int:
        return 0

    @property
    def status(self) -> Literal["ok", "down", "disabled"]:
        return "disabled"
