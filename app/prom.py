"""Prometheus metrics registry and scrape-time state collector."""

from collections.abc import Iterator, Sequence
import logging

from fastapi import FastAPI
from prometheus_client import (
    CollectorRegistry,
    Counter,
    GCCollector,
    Histogram,
    PlatformCollector,
    ProcessCollector,
    disable_created_metrics,
)
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

from app.model_store import CATEGORY_FIELDS, FIELD_TO_COLUMN, NUMERIC_FIELDS
from app.validation import FieldError
from app.version import APP_VERSION

# Process-wide: nothing uses the *_created timestamp series.
disable_created_metrics()

logger = logging.getLogger("carvet.prom")

HISTOGRAM_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)
PREDICTION_BUCKETS = (4, 5, 6, 7, 8, 9, 10, 12, 14, 16, 20, 25, 30)
_MODEL_YEAR_OUT_OF_RANGE_PREFIX = "model_year:out_of_range"


def normalize_error_code(code: str) -> str:
    """Strip user-supplied year suffixes from model_year:out_of_range codes for Prometheus labels."""
    if code.startswith(_MODEL_YEAR_OUT_OF_RANGE_PREFIX):
        return _MODEL_YEAR_OUT_OF_RANGE_PREFIX
    return code


class _StateCollector(Collector):
    """Reads DB health, write failures, model info, and search index size from app.state on scrape."""

    def __init__(self, app: FastAPI) -> None:
        self._app = app

    def collect(self) -> Iterator[Metric]:
        try:
            recorder = getattr(self._app.state, "recorder", None)
            if recorder is not None:
                status = recorder.status
                yield GaugeMetricFamily(
                    "carvet_db_up",
                    "1 when the MySQL recorder status is ok, else 0.",
                    value=1.0 if status == "ok" else 0.0,
                )
                yield GaugeMetricFamily(
                    "carvet_db_enabled",
                    "1 when MySQL recording is enabled (status ok or down), 0 when disabled.",
                    value=1.0 if status in ("ok", "down") else 0.0,
                )
                yield CounterMetricFamily(
                    "carvet_db_write_failures",
                    "Total MySQL recorder write failures since process start.",
                    value=float(getattr(recorder, "failures", 0)),
                )
        except Exception:
            logger.exception("failed to collect DB state metrics")

        try:
            bundle = getattr(self._app.state, "bundle", None)
            if bundle is not None:
                info = GaugeMetricFamily(
                    "carvet_model_info",
                    "Static build and model version information (always 1).",
                    labels=["app_version", "model_version", "sha256"],
                )
                info.add_metric([APP_VERSION, bundle.card.version, bundle.model_sha256], 1.0)
                yield info
        except Exception:
            logger.exception("failed to collect model info metric")

        try:
            search = getattr(self._app.state, "search", None)
            if search is not None:
                yield GaugeMetricFamily(
                    "carvet_search_rows",
                    "Number of vehicle rows loaded in the search index.",
                    value=float(len(search.rows)),
                )
        except Exception:
            logger.exception("failed to collect search rows metric")


class PromMetrics:
    """Per-app Prometheus registry and request instrumentation."""

    def __init__(self, app: FastAPI) -> None:
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        PlatformCollector(registry=self.registry)
        GCCollector(registry=self.registry)

        self._requests = Counter(
            "carvet_http_requests",
            "Total HTTP requests handled by route and numeric status code.",
            ["route", "status"],
            registry=self.registry,
        )
        self._duration = Histogram(
            "carvet_http_request_duration_seconds",
            "HTTP request latency in seconds by route.",
            ["route"],
            buckets=HISTOGRAM_BUCKETS,
            registry=self.registry,
        )
        self._errors = Counter(
            "carvet_errors",
            "Total error codes recorded by route and error code.",
            ["route", "code"],
            registry=self.registry,
        )
        self._predictions = Histogram(
            "carvet_prediction_l_per_100km",
            "Predicted combined fuel consumption in L/100 km by fuel type and model version.",
            ["fuel_type", "model_version"],
            buckets=PREDICTION_BUCKETS,
            registry=self.registry,
        )
        self._unknown_category = Counter(
            "carvet_unknown_category",
            "Total /predict inputs with a category not in the fitted OneHotEncoder, by dataset column.",
            ["field"],
            registry=self.registry,
        )
        self._input_out_of_range = Counter(
            "carvet_input_out_of_range",
            "Total /predict numeric inputs outside the training range, by dataset column.",
            ["field"],
            registry=self.registry,
        )
        for field in CATEGORY_FIELDS:
            self._unknown_category.labels(field=FIELD_TO_COLUMN[field])
        for field in NUMERIC_FIELDS:
            self._input_out_of_range.labels(field=FIELD_TO_COLUMN[field])
        self.registry.register(_StateCollector(app))

    def observe(self, route: str, status: int, latency_ms: float, codes: Sequence[str]) -> None:
        self._requests.labels(route=route, status=str(status)).inc()
        self._duration.labels(route=route).observe(latency_ms / 1000.0)
        for code in codes:
            self._errors.labels(route=route, code=normalize_error_code(code)).inc()

    def observe_prediction(self, fuel_type: str, model_version: str, fuel_l_per_100km: float) -> None:
        self._predictions.labels(fuel_type=fuel_type, model_version=model_version).observe(fuel_l_per_100km)

    def observe_input_errors(self, errors: Sequence[FieldError]) -> None:
        seen: set[tuple[str, str]] = set()
        for err in errors:
            if err.type == "unknown_category":
                counter = self._unknown_category
            elif err.type == "out_of_range":
                counter = self._input_out_of_range
            else:
                continue
            key = (err.type, err.field)
            if key in seen:
                continue
            seen.add(key)
            column = FIELD_TO_COLUMN.get(err.field)
            if column is None:
                logger.warning("skipping input error metric for unmapped field %r", err.field)
                continue
            counter.labels(field=column).inc()
