"""Apply migrations/NNN_*.sql in order. Reads CARVET_MIGRATE_DB_URL from the environment only
(never .env). Usage: CARVET_MIGRATE_DB_URL=mysql+pymysql://admin:...@host/carvet python scripts/migrate.py
"""

import os
import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, create_engine, text

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"
_NAME = re.compile(r"^\d{3}_.+\.sql$")


def _statements(sql: str) -> list[str]:
    no_comments = "\n".join(line.split("--", 1)[0] for line in sql.splitlines())
    return [s.strip() for s in no_comments.split(";") if s.strip()]


def apply_migrations(engine: Engine, migrations_dir: Path) -> list[str]:
    files = sorted(p for p in Path(migrations_dir).iterdir() if _NAME.match(p.name))
    applied: list[str] = []
    with engine.connect() as conn:
        exists = conn.dialect.has_table(conn, "schema_migrations")
        done = (
            {r[0] for r in conn.execute(text("SELECT version FROM schema_migrations"))} if exists else set()
        )
        conn.rollback()
        for path in files:
            version = path.stem
            if version in done:
                continue
            for stmt in _statements(path.read_text()):
                conn.execute(text(stmt))
            conn.execute(
                text("INSERT INTO schema_migrations (version, applied_at) VALUES (:v, :t)"),
                {"v": version, "t": datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")},
            )
            conn.commit()  # MySQL DDL commits implicitly; the bookkeeping row follows each file
            applied.append(version)
    return applied


def main() -> int:
    url = os.environ.get("CARVET_MIGRATE_DB_URL", "")
    if not url:
        print("CARVET_MIGRATE_DB_URL is not set (admin connection string; set it in the shell only).", file=sys.stderr)
        return 2
    engine = create_engine(url)
    try:
        applied = apply_migrations(engine, MIGRATIONS_DIR)
    finally:
        engine.dispose()
    print("applied: " + ", ".join(applied) if applied else "nothing to apply")
    return 0


if __name__ == "__main__":
    sys.exit(main())
