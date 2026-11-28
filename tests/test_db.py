import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.db import DbRecorder, MetricsRow, make_recorder, metadata, prediction_log, request_metrics, search_miss
from app.main import create_app
from app.recording import NullRecorder, PredictionRecord
from scripts.migrate import apply_migrations

ROOT = Path(__file__).resolve().parent.parent
UNREACHABLE = "mysql+pymysql://u:p@127.0.0.1:1/carvet"


def sample_record(created_at=None) -> PredictionRecord:
    return PredictionRecord(
        created_at=created_at or datetime.now(UTC),
        model_version="v1",
        model_year=2020,
        make="TOYOTA",
        vehicle_class="SUV",
        engine_size_l=2.5,
        cylinders=4,
        transmission="AS8",
        fuel_type="X",
        fuel_pred=8.123456789,
        co2_pred=190.987654321,
        warning_codes="make:low_data",
        latency_ms=1.5,
        vehicle_id=7,
    )


def test_record_prediction(sqlite_recorder):
    rec = sample_record()
    sqlite_recorder.record_prediction(rec)
    with sqlite_recorder.engine.connect() as conn:
        rows = conn.execute(select(prediction_log)).mappings().all()
    assert len(rows) == 1
    row = dict(rows[0])
    assert row.pop("id") == 1
    assert row.pop("created_at") == rec.created_at.replace(tzinfo=None)
    expected = {k: v for k, v in vars(rec).items() if k != "created_at"}
    assert row == expected
    assert sqlite_recorder.status == "ok" and sqlite_recorder.failures == 0


def test_record_search_miss(sqlite_recorder):
    sqlite_recorder.record_search_miss("toyta corola", 41.5)
    sqlite_recorder.record_search_miss("zzz", None)
    with sqlite_recorder.engine.connect() as conn:
        rows = conn.execute(select(search_miss).order_by(search_miss.c.id)).mappings().all()
    assert [(r["normalized_query"], r["best_score"]) for r in rows] == [("toyta corola", 41.5), ("zzz", None)]
    assert rows[0]["created_at"].tzinfo is None


def test_write_metrics_with_error_codes(sqlite_recorder):
    minute = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    codes = {"model_year:out_of_range:2027": 3, "make:unknown_category": 1}
    sqlite_recorder.write_metrics(
        [
            MetricsRow(minute, "predict", 5, 1, 4, 0, 1.0, 2.0, codes, 0),
            MetricsRow(minute, "health", 1, 1, 0, 0),
        ]
    )
    with sqlite_recorder.engine.connect() as conn:
        rows = {r["route"]: r for r in conn.execute(select(request_metrics)).mappings()}
    assert rows["predict"]["error_codes"] == codes
    assert rows["predict"]["minute"] == datetime(2026, 11, 28, 10, 5)
    assert rows["predict"]["status_4xx"] == 4 and rows["predict"]["p95_ms"] == 2.0
    assert rows["health"]["db_write_failures"] == 0 and rows["health"]["p50_ms"] is None


def test_purge_older_than(sqlite_recorder):
    now = datetime.now(UTC)
    old, recent = now - timedelta(days=400), now - timedelta(days=10)
    sqlite_recorder.record_prediction(sample_record(old))
    sqlite_recorder.record_prediction(sample_record(recent))
    with sqlite_recorder.engine.begin() as conn:
        conn.execute(
            search_miss.insert(),
            [
                {"created_at": old.replace(tzinfo=None), "normalized_query": "a", "best_score": None},
                {"created_at": recent.replace(tzinfo=None), "normalized_query": "b", "best_score": None},
            ],
        )
    sqlite_recorder.write_metrics([MetricsRow(old, "predict", 1, 1, 0, 0), MetricsRow(recent, "predict", 1, 1, 0, 0)])
    assert sqlite_recorder.purge_older_than(365) == 3
    with sqlite_recorder.engine.connect() as conn:
        for table in (prediction_log, search_miss, request_metrics):
            assert len(conn.execute(select(table)).all()) == 1


def test_unreachable_db_never_raises():
    r = make_recorder(UNREACHABLE)
    try:
        assert r.status == "down"  # startup ping failed
        r.record_prediction(sample_record())
        assert r.failures == 1 and r.status == "down"
        r.record_search_miss("x", None)
        r.write_metrics([MetricsRow(datetime.now(UTC), "predict", 1, 1, 0, 0)])
        assert r.purge_older_than(365) == 0  # skipped while down, and not counted as a write
        assert r.failures == 3
    finally:
        r.close()


def test_non_sqlalchemy_errors_are_swallowed(sqlite_recorder):
    bad = sample_record()
    bad.created_at = "not a datetime"  # type: ignore[assignment]
    sqlite_recorder.record_prediction(bad)
    sqlite_recorder.write_metrics([object()])
    assert sqlite_recorder.failures == 2 and sqlite_recorder.status == "ok"  # not connectivity errors


def test_integrity_error_counts_but_stays_ok(sqlite_recorder):
    minute = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    sqlite_recorder.write_metrics([MetricsRow(minute, "predict", 1, 1, 0, 0)])
    sqlite_recorder.write_metrics([MetricsRow(minute, "predict", 1, 1, 0, 0)])  # duplicate key
    assert sqlite_recorder.failures == 1
    assert sqlite_recorder.status == "ok"
    assert sqlite_recorder._thread is None


def test_empty_error_codes_is_sql_null(sqlite_recorder):
    minute = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    sqlite_recorder.write_metrics([MetricsRow(minute, "health", 1, 1, 0, 0)])
    with sqlite_recorder.engine.connect() as conn:
        n = conn.execute(select(request_metrics).where(request_metrics.c.error_codes.is_(None))).all()
    assert len(n) == 1


def test_retry_recovers_and_close_stops_thread():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    metadata.create_all(engine)
    rec = DbRecorder(engine, retry_interval_s=0.01)
    real_begin = engine.begin

    def flaky_begin():
        engine.begin = real_begin  # fail once, then behave
        raise OperationalError("INSERT", {}, Exception("lost connection"))

    engine.begin = flaky_begin
    rec.record_prediction(sample_record())  # fails -> down -> retry thread pings the healthy engine
    rec._thread.join(timeout=5)
    assert rec.status == "ok" and rec.failures == 1
    rec.close()


def test_close_stops_retry_thread():
    r = make_recorder(UNREACHABLE)
    thread = r._thread
    assert thread is not None and thread.is_alive()
    r.close()
    assert not thread.is_alive()
    assert "carvet-db-retry" not in [t.name for t in threading.enumerate()]


def test_make_recorder_empty_is_null():
    assert isinstance(make_recorder(""), NullRecorder)


def test_app_works_with_db_down(fake_models_dir, valid):
    settings = Settings(models_dir=fake_models_dir, db_url=UNREACHABLE)
    with TestClient(create_app(settings)) as c:
        assert c.get("/health").json()["db"] == "down"
        assert c.post("/predict", json=valid).status_code == 200
        assert c.get("/health").json()["db"] == "down"
    assert "carvet-db-retry" not in [t.name for t in threading.enumerate()]


def _sql_schema(sql: str) -> dict[str, set[str]]:
    sql = re.sub(r"--[^\n]*", "", sql)
    tables = {}
    for name, body in re.findall(r"CREATE TABLE (\w+) \((.*?)\n\);", sql, re.S):
        items, depth, cur = [], 0, ""
        for ch in body:
            depth += ch == "("
            depth -= ch == ")"
            if ch == "," and depth == 0:
                items.append(cur)
                cur = ""
            else:
                cur += ch
        items.append(cur)
        cols = set()
        for item in items:
            first = item.split()[0]
            if first.upper() not in {"KEY", "PRIMARY", "UNIQUE"}:
                cols.add(first)
        tables[name] = cols
    return tables


def test_sql_matches_metadata():
    # The tables after every migration, in order, must match the SQLAlchemy metadata.
    schema: dict = {}
    for path in sorted((ROOT / "migrations").glob("[0-9][0-9][0-9]_*.sql")):
        sql = path.read_text()
        schema.update(_sql_schema(sql))
        for table, column in re.findall(r"ALTER TABLE (\w+)[^;]*?ADD COLUMN (\w+)", re.sub(r"--[^\n]*", "", sql), re.S):
            schema[table].add(column)
    schema.pop("schema_migrations")
    assert schema == {t.name: {c.name for c in t.columns} for t in metadata.sorted_tables}


def test_apply_migrations_order_and_idempotent(tmp_path):
    (tmp_path / "002_b.sql").write_text("CREATE TABLE b (id INTEGER); -- note; here\nINSERT INTO b VALUES (1);")
    (tmp_path / "001_a.sql").write_text(
        "CREATE TABLE schema_migrations (version VARCHAR(64) PRIMARY KEY, applied_at DATETIME NOT NULL);\n"
        "CREATE TABLE a (id INTEGER);"
    )
    (tmp_path / "notes.txt").write_text("ignored")
    engine = create_engine("sqlite://", poolclass=StaticPool)
    assert apply_migrations(engine, tmp_path) == ["001_a", "002_b"]
    assert apply_migrations(engine, tmp_path) == []
    engine.dispose()


def _sqlite_engine_factory(seen):
    """create_engine stand-in: remember the URL, return an in-memory SQLite engine with the real migrations."""

    def factory(url, **kwargs):
        seen.append(url)
        return create_engine("sqlite://", poolclass=StaticPool)

    return factory


def _answers(monkeypatch, lines, password="p@ss:w/rd#1"):
    it = iter(lines)
    monkeypatch.setattr("builtins.input", lambda prompt="": next(it))
    monkeypatch.setattr("scripts.migrate.getpass.getpass", lambda prompt="": password)
    monkeypatch.setattr("scripts.migrate.sys.stdin.isatty", lambda: True)


def _sqlite_migrations(tmp_path):
    (tmp_path / "001_a.sql").write_text(
        "CREATE TABLE schema_migrations (version VARCHAR(64) PRIMARY KEY, applied_at DATETIME NOT NULL);\n"
        "CREATE TABLE a (id INTEGER);"
    )
    return tmp_path


def test_migrate_asks_for_connection_and_builds_url(monkeypatch, tmp_path, capsys):
    import scripts.migrate as m

    seen = []
    monkeypatch.delenv("CARVET_MIGRATE_DB_URL", raising=False)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", _sqlite_migrations(tmp_path))
    monkeypatch.setattr(m, "create_engine", _sqlite_engine_factory(seen))
    # host, port (default), database (default), user, confirm
    _answers(monkeypatch, ["10.0.0.5", "", "", "admin", "y"])
    assert m.main() == 0
    url = seen[0]
    assert (url.drivername, url.host, url.port, url.database, url.username) == (
        "mysql+pymysql", "10.0.0.5", 3306, "carvet", "admin"
    )
    assert url.password == "p@ss:w/rd#1"  # special characters need no manual encoding
    out = capsys.readouterr().out
    assert "001_a" in out and "applied: 001_a" in out
    assert "p@ss:w/rd#1" not in out


def test_migrate_does_nothing_without_confirmation(monkeypatch, tmp_path, capsys):
    import scripts.migrate as m

    monkeypatch.delenv("CARVET_MIGRATE_DB_URL", raising=False)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", _sqlite_migrations(tmp_path))
    monkeypatch.setattr(m, "create_engine", _sqlite_engine_factory([]))
    _answers(monkeypatch, ["localhost", "", "", "admin", "n"])
    assert m.main() != 0
    assert "applied" not in capsys.readouterr().out


def test_migrate_reports_nothing_pending_without_asking(monkeypatch, tmp_path, capsys):
    import scripts.migrate as m

    engine = create_engine("sqlite://", poolclass=StaticPool)
    m.apply_migrations(engine, _sqlite_migrations(tmp_path))
    monkeypatch.delenv("CARVET_MIGRATE_DB_URL", raising=False)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", tmp_path)
    monkeypatch.setattr(m, "create_engine", lambda url, **kw: engine)
    _answers(monkeypatch, ["localhost", "", "", "admin"])  # no confirmation answer is consumed
    assert m.main() == 0
    assert "nothing to apply" in capsys.readouterr().out


def test_migrate_rejects_bad_port_then_asks_again(monkeypatch, tmp_path):
    import scripts.migrate as m

    seen = []
    monkeypatch.delenv("CARVET_MIGRATE_DB_URL", raising=False)
    monkeypatch.setattr(m, "MIGRATIONS_DIR", _sqlite_migrations(tmp_path))
    monkeypatch.setattr(m, "create_engine", _sqlite_engine_factory(seen))
    _answers(monkeypatch, ["db", "abc", "3307", "", "", "admin", "y"])  # empty user is asked again
    assert m.main() == 0
    assert seen[0].port == 3307 and seen[0].username == "admin"


def test_migrate_connection_error_is_short_and_hides_password(monkeypatch, capsys):
    import scripts.migrate as m

    monkeypatch.delenv("CARVET_MIGRATE_DB_URL", raising=False)
    _answers(monkeypatch, ["127.0.0.1", "1", "", "admin"], password="secret-pw")
    assert m.main() != 0
    err = capsys.readouterr().err
    assert "cannot connect" in err.lower()
    assert "secret-pw" not in err and "Traceback" not in err


def test_migrate_without_terminal_or_url_explains(monkeypatch, capsys):
    import scripts.migrate as m

    monkeypatch.delenv("CARVET_MIGRATE_DB_URL", raising=False)
    monkeypatch.setattr("scripts.migrate.sys.stdin.isatty", lambda: False)
    assert m.main() != 0
    assert "terminal" in capsys.readouterr().err


def test_migrate_url_env_skips_questions(monkeypatch, tmp_path, capsys):
    import scripts.migrate as m

    seen = []
    monkeypatch.setenv("CARVET_MIGRATE_DB_URL", "mysql+pymysql://admin:pw@db/carvet")
    monkeypatch.setattr(m, "MIGRATIONS_DIR", _sqlite_migrations(tmp_path))
    monkeypatch.setattr(m, "create_engine", _sqlite_engine_factory(seen))
    monkeypatch.setattr("builtins.input", lambda prompt="": pytest.fail("must not ask"))
    assert m.main() == 0
    assert str(seen[0]).startswith("mysql+pymysql://admin")
    assert "applied: 001_a" in capsys.readouterr().out


def test_pool_timeout_is_a_failed_write_not_an_outage():
    # A full pool means the DB is busy, not gone: drop this write, keep writing the others.
    from sqlalchemy.exc import TimeoutError as PoolTimeoutError

    class Boom:
        def begin(self):
            raise PoolTimeoutError("QueuePool limit reached")

    r = DbRecorder(Boom(), retry_interval_s=3600)
    try:
        r.record_prediction(sample_record())
        assert r.failures == 1 and r.status == "ok" and r._thread is None
    finally:
        r.close()


def test_mysql_engine_bounds_waits(monkeypatch):
    import app.db as db

    seen = {}

    def fake_create_engine(url, **kw):
        seen.update(kw)
        return create_engine("sqlite://")

    monkeypatch.setattr(db, "create_engine", fake_create_engine)
    r = make_recorder("mysql+pymysql://u:p@h/db")
    r.close()
    assert seen["connect_args"] == {"connect_timeout": 3, "read_timeout": 5, "write_timeout": 5}
    assert seen["pool_timeout"] == 5 and seen["pool_recycle"] == 1800 and seen["pool_pre_ping"] is True


def test_carvet_logger_warning_has_handler(capfd):
    import logging

    from app.logging_setup import configure_logging

    configure_logging("WARNING")
    logging.getLogger("carvet.db").warning("db ping failed")
    logging.getLogger("carvet.db").info("hidden")
    err = capfd.readouterr().err
    assert "WARNING carvet.db: db ping failed" in err and "hidden" not in err


def test_writes_are_skipped_while_down(sqlite_recorder):
    # While the DB is down, a write must not tie up a thread on a connect or pool timeout.
    sqlite_recorder._mark_down()
    calls = []
    sqlite_recorder.engine.begin = lambda: calls.append(1) or (_ for _ in ()).throw(AssertionError("no connect"))
    sqlite_recorder.record_prediction(sample_record())
    sqlite_recorder.record_search_miss("x", None)
    sqlite_recorder.write_metrics([MetricsRow(datetime.now(UTC), "predict", 1, 1, 0, 0)])
    assert calls == [] and sqlite_recorder.failures == 3 and sqlite_recorder.status == "down"


def test_two_processes_flush_the_same_minute(sqlite_recorder):
    # A rolling update or a second replica writes its own rows; neither batch is lost.
    other = DbRecorder(sqlite_recorder.engine)
    minute = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    sqlite_recorder.write_metrics([MetricsRow(minute, "predict", 3, 3, 0, 0)])
    other.write_metrics([MetricsRow(minute, "predict", 2, 2, 0, 0)])
    assert sqlite_recorder.failures == 0 and other.failures == 0
    assert sqlite_recorder.instance != other.instance
    with sqlite_recorder.engine.connect() as conn:
        counts = sorted(r.count for r in conn.execute(select(request_metrics)))
    assert counts == [2, 3]


def test_failed_write_log_names_the_table(sqlite_recorder, caplog):
    sqlite_recorder.write_metrics([object()])
    assert any("request_metrics" in r.getMessage() for r in caplog.records if r.name == "carvet.db")


def _op_error(errno):
    import pymysql
    return OperationalError("INSERT", {}, pymysql.err.OperationalError(errno, "server says no"))


@pytest.mark.parametrize("errno", [1054, 1142, 1205, 1213])
def test_server_side_errors_do_not_mark_down(sqlite_recorder, errno):
    # MySQL answered: the database is up, only this write was rejected (unknown column, no grant, lock).
    sqlite_recorder.engine.begin = lambda: (_ for _ in ()).throw(_op_error(errno))
    sqlite_recorder.record_prediction(sample_record())
    assert sqlite_recorder.failures == 1 and sqlite_recorder.status == "ok" and sqlite_recorder._thread is None


@pytest.mark.parametrize("errno", [2003, 2006, 2013, 1045])
def test_connection_errors_mark_down(errno):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    rec = DbRecorder(engine, retry_interval_s=3600)
    try:
        engine.begin = lambda: (_ for _ in ()).throw(_op_error(errno))
        rec.record_prediction(sample_record())
        assert rec.status == "down"
    finally:
        rec.close()


def test_retry_thread_clears_itself_so_a_new_outage_starts_a_new_one():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    metadata.create_all(engine)
    rec = DbRecorder(engine, retry_interval_s=0.01)
    try:
        rec._mark_down()
        first = rec._thread
        first.join(timeout=5)
        assert rec.status == "ok" and rec._thread is None  # cleared together with the status
        rec._mark_down()
        assert rec._thread is not None and rec._thread is not first
    finally:
        rec.close()


def test_write_metrics_reports_success(sqlite_recorder):
    row = MetricsRow(datetime(2026, 11, 28, 10, 5, tzinfo=UTC), "predict", 1, 1, 0, 0)
    assert sqlite_recorder.write_metrics([row]) == []  # nothing dropped
    sqlite_recorder._mark_down()
    assert sqlite_recorder.write_metrics([row]) == [row]  # skipped while down: all dropped


def test_migration_splitter_respects_quotes():
    from scripts.migrate import _statements

    sql = ("UPDATE t SET note = 'a -- b; c' WHERE id = 1;\n"
           "-- a comment; with a semicolon\n"
           "CREATE TABLE x (id INT, s VARCHAR(9) DEFAULT 'x;y'); -- trailing\n"
           'INSERT INTO x VALUES (1, "it\'s; fine");')
    assert _statements(sql) == [
        "UPDATE t SET note = 'a -- b; c' WHERE id = 1",
        "CREATE TABLE x (id INT, s VARCHAR(9) DEFAULT 'x;y')",
        'INSERT INTO x VALUES (1, "it\'s; fine")',
    ]


def test_pool_matches_the_worker_threads():
    from app.db import make_recorder
    r = make_recorder("mysql+pymysql://u:p@127.0.0.1:1/carvet")
    try:
        assert r.engine.pool.size() + r.engine.pool._max_overflow >= 40  # AnyIO's default thread limit
    finally:
        r.close()


def test_purge_does_not_touch_a_db_that_is_down(sqlite_recorder):
    sqlite_recorder._mark_down()
    sqlite_recorder.engine.begin = lambda: (_ for _ in ()).throw(AssertionError("no connect"))
    assert sqlite_recorder.purge_older_than(365) == 0
    assert sqlite_recorder.failures == 0  # not a request write


def test_duplicate_metrics_row_does_not_sink_the_batch(sqlite_recorder):
    minute = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    sqlite_recorder.write_metrics([MetricsRow(minute, "predict", 1, 1, 0, 0)])
    # The clock stepped back: (10:05, predict) comes again in a batch with other rows.
    ok = sqlite_recorder.write_metrics([MetricsRow(minute, "predict", 2, 2, 0, 0),
                                        MetricsRow(minute, "search", 3, 3, 0, 0)])
    assert len(ok) == 1 and ok[0].route == "predict" and sqlite_recorder.failures == 1
    with sqlite_recorder.engine.connect() as conn:
        rows = {(r.route, r.count) for r in conn.execute(select(request_metrics))}
    assert rows == {("predict", 1), ("search", 3)}


def test_failed_migration_says_what_was_already_applied(tmp_path):
    from scripts.migrate import MigrationError
    (tmp_path / "001_a.sql").write_text(
        "CREATE TABLE schema_migrations (version VARCHAR(64) PRIMARY KEY, applied_at DATETIME NOT NULL);\n"
        "CREATE TABLE a (id INTEGER);\nCREATE TABLE a (id INTEGER);\n"
    )
    engine = create_engine("sqlite://", poolclass=StaticPool)
    with pytest.raises(MigrationError) as e:
        apply_migrations(engine, tmp_path)
    msg = str(e.value)
    assert "001_a" in msg and "statement 3 of 3" in msg and "1-2" in msg and "already applied" in msg


def test_read_timeout_is_a_failed_write_not_an_outage(sqlite_recorder):
    import pymysql
    err = OperationalError("INSERT", {}, pymysql.err.OperationalError(
        2013, "Lost connection to MySQL server during query (timed out)"))
    sqlite_recorder.engine.begin = lambda: (_ for _ in ()).throw(err)
    sqlite_recorder.record_prediction(sample_record())
    assert sqlite_recorder.failures == 1 and sqlite_recorder.status == "ok"


def test_lost_connection_without_timeout_is_still_an_outage():
    import pymysql
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    rec = DbRecorder(engine, retry_interval_s=3600)
    try:
        err = OperationalError("INSERT", {}, pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query"))
        engine.begin = lambda: (_ for _ in ()).throw(err)
        rec.record_prediction(sample_record())
        assert rec.status == "down"
    finally:
        rec.close()


def test_write_metrics_reports_the_dropped_duplicate(sqlite_recorder):
    minute = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    sqlite_recorder.write_metrics([MetricsRow(minute, "health", 1, 1, 0, 0)])
    dup = MetricsRow(minute, "health", 1, 1, 0, 0)
    other = MetricsRow(minute, "predict", 1, 1, 0, 0)
    assert sqlite_recorder.write_metrics([dup, other]) == [dup]


def test_migration_sql_with_colons_in_literals(tmp_path):
    (tmp_path / "001_a.sql").write_text(
        "CREATE TABLE schema_migrations (version VARCHAR(64) PRIMARY KEY, applied_at DATETIME NOT NULL);\n"
        "CREATE TABLE a (c VARCHAR(8) DEFAULT ':na');\n"
    )
    engine = create_engine("sqlite://", poolclass=StaticPool)
    assert apply_migrations(engine, tmp_path) == ["001_a"]


def test_migration_statements_skip_driver_formatting(tmp_path, monkeypatch):
    # pymysql %-formats a statement whenever parameters are passed (even {}); "100%" must survive.
    from sqlalchemy.engine import Connection

    seen = []
    real = Connection.exec_driver_sql

    def spy(self, statement, parameters=None, execution_options=None):
        seen.append((statement, (execution_options or {}).get("no_parameters")))
        return real(self, statement, parameters, execution_options)

    monkeypatch.setattr(Connection, "exec_driver_sql", spy)
    (tmp_path / "001_a.sql").write_text(
        "CREATE TABLE schema_migrations (version VARCHAR(64) PRIMARY KEY, applied_at DATETIME NOT NULL);\n"
        "CREATE TABLE a (note VARCHAR(20) DEFAULT 'done 100%');\n"
    )
    engine = create_engine("sqlite://", poolclass=StaticPool)
    assert apply_migrations(engine, tmp_path) == ["001_a"]
    ours = [(st, flag) for st, flag in seen if st.startswith("CREATE TABLE")]  # not SQLAlchemy's own PRAGMAs
    assert len(ours) == 2 and all(flag is True for _, flag in ours)


def test_per_row_fallback_reports_only_rows_not_written(sqlite_recorder):
    from sqlalchemy.exc import OperationalError as OpErr
    minute = datetime(2026, 11, 28, 10, 5, tzinfo=UTC)
    sqlite_recorder.write_metrics([MetricsRow(minute, "predict", 1, 1, 0, 0)])  # makes the batch collide
    health, predict, search = (MetricsRow(minute, r, 1, 1, 0, 0) for r in ("health", "predict", "search"))
    real_begin, calls = sqlite_recorder.engine.begin, []

    def begin():
        calls.append(1)
        if len(calls) == 4:  # batch, health, predict (duplicate) ... then search hits a timeout
            raise OpErr("INSERT", {}, Exception("timed out"))
        return real_begin()

    sqlite_recorder.engine.begin = begin
    dropped = sqlite_recorder.write_metrics([health, predict, search])
    assert health not in dropped and predict in dropped and search in dropped
