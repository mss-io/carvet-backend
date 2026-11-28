"""Apply migrations/NNN_*.sql in order, recording each one in schema_migrations.

Run it in a terminal and answer the questions:

    python scripts/migrate.py

It asks for the MySQL host, port, database, admin user and password (hidden), lists the
migrations that are not applied yet, and applies them only after you confirm. Nothing is
read from .env. For scripted runs, CARVET_MIGRATE_DB_URL (a full SQLAlchemy URL) skips the
questions and the confirmation.
"""

import getpass
import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import SQLAlchemyError

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_NAME = re.compile(r"^\d{3}_.+\.sql$")


def _statements(sql: str) -> list[str]:
    """Split a migration into statements on ";", skipping "--" comments.

    Quote-aware: a ";" or "--" inside '...', "..." or `...` (with doubled or backslash-escaped
    quotes) is part of the statement, so string literals and defaults survive intact.
    """
    statements, cur, quote, i, n = [], [], None, 0, len(sql)
    while i < n:
        ch = sql[i]
        if quote:
            cur.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < n:
                cur.append(sql[i + 1])
                i += 2
                continue
            if ch == quote:
                if i + 1 < n and sql[i + 1] == quote:  # doubled quote inside the literal
                    cur.append(sql[i + 1])
                    i += 2
                    continue
                quote = None
        elif ch in "'\"`":
            quote = ch
            cur.append(ch)
        elif ch == "-" and sql.startswith("--", i):
            while i < n and sql[i] != "\n":
                i += 1
            continue
        elif ch == ";":
            statements.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    statements.append("".join(cur).strip())
    return [st for st in statements if st]


def _files(migrations_dir: Path) -> list[Path]:
    return sorted(p for p in Path(migrations_dir).iterdir() if _NAME.match(p.name))


def _done(conn) -> set[str]:
    if not conn.dialect.has_table(conn, "schema_migrations"):
        return set()
    return {r[0] for r in conn.execute(text("SELECT version FROM schema_migrations"))}


class MigrationError(Exception):
    """A statement failed. Earlier statements of the same file may already be applied, because MySQL
    commits each DDL statement at once; the message says which, so the file can be finished by hand."""


def pending_migrations(engine: Engine, migrations_dir: Path) -> list[str]:
    """Versions in migrations_dir that schema_migrations does not list yet, in order."""
    with engine.connect() as conn:
        done = _done(conn)
        conn.rollback()
    return [p.stem for p in _files(migrations_dir) if p.stem not in done]


def apply_migrations(engine: Engine, migrations_dir: Path) -> list[str]:
    applied: list[str] = []
    with engine.connect() as conn:
        done = _done(conn)
        conn.rollback()
        for path in _files(migrations_dir):
            version = path.stem
            if version in done:
                continue
            statements = _statements(path.read_text())
            for n, stmt in enumerate(statements, start=1):
                try:
                    # Raw SQL: text() would read ":name" inside a string literal as a bind parameter,
                    # and no_parameters stops pymysql from %-formatting it ("100%" stays as written).
                    conn.exec_driver_sql(stmt, execution_options={"no_parameters": True})
                except Exception as exc:
                    conn.rollback()
                    done_part = (
                        f" Statements 1-{n - 1} of this file were already applied (MySQL commits each "
                        "DDL statement at once), so running the script again will fail on them. Fix the "
                        f"cause, run statements {n}-{len(statements)} by hand, then record the version with: "
                        f"INSERT INTO schema_migrations (version, applied_at) VALUES ('{version}', NOW());"
                        if n > 1 else " Nothing from this file was applied; fix the cause and run the script again."
                    )
                    first_line = stmt.splitlines()[0][:80]
                    reason = getattr(exc, "orig", None) or exc.__class__.__name__
                    raise MigrationError(
                        f"Migration {version} failed at statement {n} of {len(statements)} "
                        f"({first_line}): {reason}.{done_part}"
                    ) from exc
            conn.execute(
                text("INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :t)"),
                {"v": version, "t": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")},
            )
            conn.commit()  # MySQL DDL commits implicitly; the bookkeeping row follows each file
            applied.append(version)
    return applied


def _ask(prompt: str, default: str | None = None) -> str:
    """Ask until there is an answer; an empty answer takes the default when there is one."""
    label = f"{prompt} [{default}]: " if default is not None else f"{prompt}: "
    while True:
        answer = input(label).strip()
        if answer:
            return answer
        if default is not None:
            return default


def _ask_port() -> int:
    while True:
        answer = _ask("MySQL port", "3306")
        if answer.isdigit() and 0 < int(answer) < 65536:
            return int(answer)
        print("Enter a port number between 1 and 65535.")


def _ask_url() -> URL:
    host = _ask("MySQL host", "localhost")
    port = _ask_port()
    database = _ask("Database", "carvet")
    user = _ask("Admin user (needs CREATE, ALTER, INDEX, DROP on the database)")
    password = getpass.getpass("Admin password: ")
    # URL.create escapes the password, so characters like @ / : # need no manual encoding.
    return URL.create("mysql+pymysql", username=user, password=password, host=host, port=port, database=database)


def main() -> int:
    env_url = os.environ.get("CARVET_MIGRATE_DB_URL", "")
    if env_url:
        url: URL | str = env_url
    elif sys.stdin.isatty():
        url = _ask_url()
    else:
        print(
            "Run this script in a terminal so it can ask for the connection details "
            "(docker compose run gives it one), or set CARVET_MIGRATE_DB_URL for a scripted run.",
            file=sys.stderr,
        )
        return 2

    engine = create_engine(url, connect_args={"connect_timeout": 5} if not env_url else {})
    try:
        try:
            pending = pending_migrations(engine, MIGRATIONS_DIR)
        except SQLAlchemyError as e:
            reason = getattr(e, "orig", None) or e.__class__.__name__
            print(f"Cannot connect to the database: {reason}", file=sys.stderr)
            return 1
        if not pending:
            print("nothing to apply")
            return 0
        print("Migrations to apply: " + ", ".join(pending))
        if not env_url:
            answer = input(f"Apply {len(pending)} migration(s)? [y/N]: ").strip().lower()
            if answer not in ("y", "yes"):
                print("Stopped. Nothing was changed.")
                return 1
        try:
            applied = apply_migrations(engine, MIGRATIONS_DIR)
        except MigrationError as e:
            print(str(e), file=sys.stderr)
            return 1
    finally:
        engine.dispose()
    print("applied: " + ", ".join(applied))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (KeyboardInterrupt, EOFError):
        # Ctrl+C can also land while a migration runs, so only "Stopped": check schema_migrations.
        print("\nStopped. Run the script again: it lists what is still to apply.", file=sys.stderr)
        sys.exit(130)
