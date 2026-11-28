"""In-memory request metrics (spec section 10) and the per-minute flush into request_metrics.

Two views of the same observations:
- totals since process start, served by /internal/stats via snapshot();
- per-minute buckets, handed out exactly once by drain_completed_minutes() for the DB flush.
"""

import asyncio
import logging
import threading
import time
from collections import Counter, deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import numpy as np
from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from app.db import MetricsRow

logger = logging.getLogger("carvet.metrics")

MAX_SAMPLES = 10_000  # latency samples kept per route per minute (and per route for the totals)
FLUSH_INTERVAL_S = 60.0  # module constants so tests can monkeypatch them; no env var
PURGE_INTERVAL_S = 24 * 3600.0
RETENTION_DAYS = 365
KNOWN_ROUTES = frozenset({"predict", "search", "vehicles", "meta", "health", "internal"})


@dataclass
class _Bucket:
    count: int = 0
    status_2xx: int = 0
    status_4xx: int = 0
    status_5xx: int = 0
    samples: deque = field(default_factory=lambda: deque(maxlen=MAX_SAMPLES))
    error_codes: Counter = field(default_factory=Counter)

    def add(self, status: int, latency_ms: float, error_codes: Iterable[str]) -> None:
        self.count += 1
        if 200 <= status < 300:
            self.status_2xx += 1
        elif 400 <= status < 500:
            self.status_4xx += 1
        elif status >= 500:
            self.status_5xx += 1
        self.samples.append(latency_ms)
        self.error_codes.update(error_codes)

    def percentiles(self) -> tuple[float | None, float | None]:
        if not self.samples:
            return None, None
        p50, p95 = np.percentile(np.fromiter(self.samples, dtype=float), [50, 95])
        return float(p50), float(p95)


def _minute(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(second=0, microsecond=0)


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._since = datetime.now(UTC)
        self._totals: dict[str, _Bucket] = {}
        self._minutes: dict[tuple[datetime, str], _Bucket] = {}
        # Set when nothing flushes (DB disabled): completed minutes are dropped on observe, so
        # _minutes stays bounded. Totals are kept either way.
        self.discard_completed = False
        # Newest minute handed out by drain_completed_minutes. If the wall clock steps back, a
        # request for a drained minute counts in the next minute, so no (minute, route) is written twice.
        self._drained_upto: datetime | None = None

    def observe(
        self,
        route: str,
        status: int,
        latency_ms: float,
        error_codes: list[str],
        now: datetime | None = None,
    ) -> None:
        minute = _minute(now or datetime.now(UTC))
        with self._lock:
            if self._drained_upto is not None and minute <= self._drained_upto:
                minute = self._drained_upto + timedelta(minutes=1)
            self._totals.setdefault(route, _Bucket()).add(status, latency_ms, error_codes)
            self._minutes.setdefault((minute, route), _Bucket()).add(status, latency_ms, error_codes)
            if self.discard_completed:
                for key in [k for k in self._minutes if k[0] < minute]:
                    del self._minutes[key]

    def snapshot(self) -> dict:
        with self._lock:
            routes = {}
            for route, b in sorted(self._totals.items()):
                p50, p95 = b.percentiles()
                routes[route] = {
                    "count": b.count,
                    "status_2xx": b.status_2xx,
                    "status_4xx": b.status_4xx,
                    "status_5xx": b.status_5xx,
                    "p50_ms": p50,
                    "p95_ms": p95,
                    "error_codes": dict(b.error_codes),
                }
            return {
                "since": self._since.isoformat(),
                "latency_note": f"p50_ms and p95_ms cover the last {MAX_SAMPLES} requests per route; "
                "counts cover everything since the process started.",
                "routes": routes,
            }

    def drain_completed_minutes(self, now: datetime) -> list[MetricsRow]:
        """Rows for every minute strictly before now's minute; each is returned once, then removed."""
        current = _minute(now)
        rows: list[MetricsRow] = []
        with self._lock:
            done = sorted(k for k in self._minutes if k[0] < current)
            if done:
                self._drained_upto = max(self._drained_upto or done[-1][0], done[-1][0])
            for key in done:
                b = self._minutes.pop(key)
                p50, p95 = b.percentiles()
                rows.append(
                    MetricsRow(
                        minute=key[0],
                        route=key[1],
                        count=b.count,
                        status_2xx=b.status_2xx,
                        status_4xx=b.status_4xx,
                        status_5xx=b.status_5xx,
                        p50_ms=p50,
                        p95_ms=p95,
                        error_codes=dict(b.error_codes),
                    )
                )
        return rows


async def flush_once(app: FastAPI, now: datetime) -> None:
    """Write the completed minutes to the recorder. Never raises (DB failures must not matter).

    db_write_failures: the increase in recorder.failures since the last flush whose rows were
    written. It is put on the "health" row of the first drained minute, or on that minute's first row
    if it has no health row. The count only moves on once a write succeeds, so failures during an
    outage (when these rows are dropped too) are reported by the first flush after it.
    """
    try:
        rows = app.state.metrics.drain_completed_minutes(now)
        if not rows:
            return
        recorder = app.state.recorder
        failures = getattr(recorder, "failures", 0)
        delta = failures - getattr(app.state, "metrics_failures_seen", 0)
        target = None
        if delta > 0:
            first_minute = rows[0].minute
            same = [r for r in rows if r.minute == first_minute]
            target = next((r for r in same if r.route == "health"), same[0])
            target.db_write_failures = delta
        result = await run_in_threadpool(recorder.write_metrics, rows)
        # write_metrics returns the rows it could not write. Older or fake recorders may return
        # None or a bool: None/True mean "all written", False means "nothing written".
        dropped = list(rows) if result is False else ([] if result in (None, True) else result)
        if target is None or not any(r is target for r in dropped):
            app.state.metrics_failures_seen = failures  # the delta reached the database
    except Exception:
        logger.exception("metrics flush failed")


async def flush_loop(app: FastAPI) -> None:
    """Purge once at startup, then flush every FLUSH_INTERVAL_S and purge every PURGE_INTERVAL_S."""
    recorder = app.state.recorder
    last_purge = None
    while True:
        try:
            due = last_purge is None or time.monotonic() - last_purge >= PURGE_INTERVAL_S
            # While the DB is down the purge would be skipped: try again on the next tick, not in a day.
            if due and getattr(recorder, "status", "ok") != "down":
                last_purge = time.monotonic()
                await run_in_threadpool(recorder.purge_older_than, RETENTION_DAYS)
        except Exception:
            logger.exception("purge failed")
        await asyncio.sleep(FLUSH_INTERVAL_S)
        await flush_once(app, datetime.now(UTC))
