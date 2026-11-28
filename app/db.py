"""MySQL recorder (spec section 9): SQLAlchemy Core, no ORM.

Every write happens in a FastAPI background task after the response. No method here may raise:
Starlette re-raises background-task exceptions, so all failures are logged, counted and swallowed.

Retry design: when the status turns "down", a daemon thread is started (lazily, at most one at a
time). It pings every RETRY_INTERVAL_S seconds until a ping succeeds (status "ok") or close() is
called. close() sets a stop event and joins the thread; the app lifespan calls it on shutdown, so
no thread outlives the app. A healthy DB never has a retry thread.
"""

import logging
import os
import secrets
import socket
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    DateTime,
    Double,
    Engine,
    Integer,
    MetaData,
    SmallInteger,
    String,
    Table,
    create_engine,
    delete,
    insert,
    text,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import DBAPIError, IntegrityError, InterfaceError, OperationalError

from app.recording import NullRecorder, PredictionRecord, Recorder

logger = logging.getLogger("carvet.db")

RETRY_INTERVAL_S = 30.0

metadata = MetaData()

_id_type = BigInteger().with_variant(mysql.BIGINT(unsigned=True), "mysql").with_variant(Integer(), "sqlite")
_dt3 = DateTime().with_variant(mysql.DATETIME(fsp=3), "mysql")

prediction_log = Table(
    "prediction_log",
    metadata,
    Column("id", _id_type, primary_key=True, autoincrement=True),
    Column("created_at", _dt3, nullable=False, index=True),
    Column("model_version", String(16), nullable=False),
    Column("model_year", SmallInteger, nullable=False),
    Column("make", String(64), nullable=False),
    Column("vehicle_class", String(64), nullable=False),
    Column("engine_size_l", Double, nullable=False),
    Column("cylinders", mysql.TINYINT().with_variant(SmallInteger(), "sqlite"), nullable=False),
    Column("transmission", String(16), nullable=False),
    Column("fuel_type", String(1), nullable=False),
    Column("fuel_pred", Double, nullable=False),
    Column("co2_pred", Double, nullable=False),
    Column("warning_codes", String(255), nullable=True),
    Column("latency_ms", Double, nullable=False),
    Column("vehicle_id", Integer, nullable=True),
)

search_miss = Table(
    "search_miss",
    metadata,
    Column("id", _id_type, primary_key=True, autoincrement=True),
    Column("created_at", _dt3, nullable=False, index=True),
    Column("normalized_query", String(64), nullable=False),
    Column("best_score", Double, nullable=True),
)

request_metrics = Table(
    "request_metrics",
    metadata,
    Column("minute", DateTime, primary_key=True),
    Column("route", String(32), primary_key=True),
    Column("count", Integer, nullable=False),
    Column("status_2xx", Integer, nullable=False),
    Column("status_4xx", Integer, nullable=False),
    Column("status_5xx", Integer, nullable=False),
    Column("p50_ms", Double, nullable=True),
    Column("p95_ms", Double, nullable=True),
    Column("error_codes", JSON(none_as_null=True), nullable=True),
    Column("db_write_failures", Integer, nullable=False, server_default="0"),
    # One row per process and minute (migration 002), so replicas and rolling updates never collide.
    Column("instance", String(64), primary_key=True, server_default=""),
)


@dataclass
class MetricsRow:
    minute: datetime  # UTC, truncated to the minute
    route: str
    count: int
    status_2xx: int
    status_4xx: int
    status_5xx: int
    p50_ms: float | None = None
    p95_ms: float | None = None
    error_codes: dict[str, int] = field(default_factory=dict)
    db_write_failures: int = 0


def _naive_utc(dt: datetime) -> datetime:
    """MySQL DATETIME has no tz: store naive UTC."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


# MySQL client and login errors: the database is unreachable or refuses the connection.
# 2002/2003 cannot connect, 2005 unknown host, 2006 gone away, 2013 lost during query,
# 2055 lost (system error), 1040 too many connections, 1045 access denied (login),
# 1129/1130 host blocked or not allowed.
CONNECTION_ERRNOS = frozenset({2002, 2003, 2005, 2006, 2013, 2055, 1040, 1045, 1129, 1130})


def _instance_id() -> str:
    """Unique per process start: host (the pod or container name) + pid + random, at most 64 chars."""
    return f"{socket.gethostname()[:40]}-{os.getpid()}-{secrets.token_hex(3)}"[:64]


class DbRecorder:
    def __init__(self, engine: Engine, retry_interval_s: float = RETRY_INTERVAL_S) -> None:
        self.engine = engine
        self.instance = _instance_id()
        self.failures = 0
        self._status: Literal["ok", "down"] = "ok"
        self._retry_interval_s = retry_interval_s
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    @property
    def status(self) -> Literal["ok", "down"]:
        return self._status

    # -- health tracking -------------------------------------------------

    def _mark_ok(self) -> None:
        with self._lock:
            self._status = "ok"

    def _mark_down(self) -> None:
        with self._lock:
            self._status = "down"
            # The retry thread clears self._thread under this lock when it succeeds, so "no thread"
            # always means "start one" (checking is_alive() could miss a thread that is exiting).
            if self._stop.is_set() or self._thread is not None:
                return
            self._thread = threading.Thread(target=self._retry_loop, name="carvet-db-retry", daemon=True)
            self._thread.start()

    @staticmethod
    def _is_connectivity_error(exc: Exception) -> bool:
        """True only when the database could not be reached or logged into.

        pymysql raises OperationalError for many server answers too (unknown column, missing grant,
        lock wait timeout, deadlock); the server is up then, so those count as bad-row failures.
        A pool timeout means every pooled connection is busy: the DB is slow, not gone, so it is a
        dropped write as well, not an outage.
        """
        if isinstance(exc, InterfaceError):
            return True
        if isinstance(exc, DBAPIError) and exc.connection_invalidated:
            return True
        if isinstance(exc, OperationalError):
            errno = exc.orig.args[0] if exc.orig is not None and exc.orig.args else None
            if errno == 2013 and "timed out" in str(exc.orig).lower():
                # Our read/write timeout fired: the server is slow (lock wait, busy I/O), not gone.
                # A server that is really gone fails the next connect with 2003 and is marked down then.
                return False
            return not isinstance(errno, int) or errno in CONNECTION_ERRNOS
        return False

    def _fail(self, table: str, exc: Exception) -> None:
        # Log the table name only: never request data (the exception text may echo parameters).
        logger.error("db write failed: %s", table, extra={"table": table}, exc_info=False)
        with self._lock:
            self.failures += 1
        # Only connectivity errors mean "down"; a bad row (IntegrityError, DataError, TypeError)
        # is counted and logged but must not flip /health or start the retry.
        if self._is_connectivity_error(exc):
            self._mark_down()

    def ping(self) -> bool:
        try:
            with self.engine.connect() as conn:
                conn.execute(text("SELECT 1"))
        except Exception:
            logger.warning("db ping failed")
            self._mark_down()
            return False
        self._mark_ok()
        return True

    def _retry_loop(self) -> None:
        while not self._stop.wait(self._retry_interval_s):
            try:
                with self.engine.connect() as conn:
                    conn.execute(text("SELECT 1"))
            except Exception:
                logger.warning("db retry ping failed")
                continue
            with self._lock:  # status and thread change together; see _mark_down
                self._status = "ok"
                self._thread = None
            return

    def close(self) -> None:
        """Stop the retry thread and release pooled connections. Safe to call twice."""
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5)
        try:
            self.engine.dispose()
        except Exception:
            logger.warning("db dispose failed")

    # -- writes ----------------------------------------------------------

    def _skip_while_down(self) -> bool:
        """While down, drop the write and count it: connecting would block a worker thread for a
        connect or pool timeout. The retry thread pings and sets the status back to "ok"."""
        if self._status != "down":
            return False
        with self._lock:
            self.failures += 1
        return True

    def record_prediction(self, rec: PredictionRecord) -> None:
        if self._skip_while_down():
            return
        try:
            values = {
                "created_at": _naive_utc(rec.created_at),
                "model_version": rec.model_version,
                "model_year": rec.model_year,
                "make": rec.make,
                "vehicle_class": rec.vehicle_class,
                "engine_size_l": rec.engine_size_l,
                "cylinders": rec.cylinders,
                "transmission": rec.transmission,
                "fuel_type": rec.fuel_type,
                "fuel_pred": rec.fuel_pred,
                "co2_pred": rec.co2_pred,
                "warning_codes": rec.warning_codes,
                "latency_ms": rec.latency_ms,
                "vehicle_id": rec.vehicle_id,
            }
            with self.engine.begin() as conn:
                conn.execute(insert(prediction_log).values(**values))
            self._mark_ok()
        except Exception as exc:
            self._fail("prediction_log", exc)

    def record_search_miss(self, query: str, best_score: float | None) -> None:
        if self._skip_while_down():
            return
        try:
            with self.engine.begin() as conn:
                conn.execute(
                    insert(search_miss).values(
                        created_at=_naive_utc(datetime.now(UTC)),
                        normalized_query=query,
                        best_score=best_score,
                    )
                )
            self._mark_ok()
        except Exception as exc:
            self._fail("search_miss", exc)

    def write_metrics(self, rows: list) -> list:
        """Insert the rows and return the ones that were NOT written (empty list: all written)."""
        if not rows:
            return []
        if self._skip_while_down():
            return list(rows)
        try:
            values = [
                {
                    "minute": _naive_utc(r.minute),
                    "route": r.route,
                    "count": r.count,
                    "status_2xx": r.status_2xx,
                    "status_4xx": r.status_4xx,
                    "status_5xx": r.status_5xx,
                    "p50_ms": r.p50_ms,
                    "p95_ms": r.p95_ms,
                    "error_codes": r.error_codes or None,
                    "db_write_failures": r.db_write_failures,
                    "instance": self.instance,
                }
                for r in rows
            ]
            dropped = []
            try:
                with self.engine.begin() as conn:
                    conn.execute(insert(request_metrics), values)
            except IntegrityError:
                # One row already exists (the wall clock stepped back over a flushed minute): insert
                # row by row so that duplicate is the only one dropped, not the whole batch.
                for i, (row, value) in enumerate(zip(rows, values)):
                    try:
                        with self.engine.begin() as conn:
                            conn.execute(insert(request_metrics).values(**value))
                    except IntegrityError as exc:
                        self._fail("request_metrics", exc)
                        dropped.append(row)
                    except Exception as exc:
                        # Any other error (timeout, lost connection): this row and the rest are not
                        # written. Rows before it are, so report exactly those that are missing.
                        self._fail("request_metrics", exc)
                        dropped.extend(rows[i:])
                        break
            self._mark_ok()
            return dropped
        except Exception as exc:
            self._fail("request_metrics", exc)
            return list(rows)

    def purge_older_than(self, days: int) -> int:
        if self._status == "down":
            return 0  # the retry thread will bring it back; housekeeping is not a request write
        try:
            cutoff = _naive_utc(datetime.now(UTC)) - timedelta(days=days)
            total = 0
            with self.engine.begin() as conn:
                for table, col in (
                    (prediction_log, prediction_log.c.created_at),
                    (search_miss, search_miss.c.created_at),
                    (request_metrics, request_metrics.c.minute),
                ):
                    total += conn.execute(delete(table).where(col < cutoff)).rowcount
            self._mark_ok()
            return total
        except Exception as exc:
            self._fail("purge", exc)
            return 0


def make_recorder(db_url: str) -> Recorder:
    if not db_url:
        return NullRecorder()
    try:
        engine = create_engine(
            db_url,
            pool_pre_ping=True,
            # Background writes run on AnyIO's 40 worker threads: give each of them a connection.
            pool_size=10,
            max_overflow=30,
            pool_timeout=5,
            pool_recycle=1800,
            connect_args={"connect_timeout": 3, "read_timeout": 5, "write_timeout": 5},
        )
    except Exception:
        logger.error("db engine creation failed; recording disabled")
        return NullRecorder()
    recorder = DbRecorder(engine)
    recorder.ping()  # one startup ping; on failure the retry thread takes over
    return recorder
