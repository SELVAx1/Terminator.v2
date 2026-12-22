"""Versioned SQL migration runner for Supabase/Postgres.

Migrations are never applied by hand. Each file NNNN_name.sql in migrations/
is checksummed with SHA-256 and recorded in schema_migrations.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent.parent / "migrations"


@dataclass(frozen=True)
class MigrationFile:
    version: str
    name: str
    path: Path
    sql: str
    checksum: str


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[MigrationFile]:
    """Load and checksum all SQL migration files in version order."""
    if not directory.exists():
        raise FileNotFoundError(f"Migrations directory not found: {directory}")
    files: list[MigrationFile] = []
    for path in sorted(directory.glob("*.sql")):
        stem = path.stem
        if "_" not in stem:
            raise ValueError(f"Migration filename must start with '<version>_': {path.name}")
        version, name = stem.split("_", 1)
        sql = path.read_text(encoding="utf-8")
        checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
        files.append(MigrationFile(version=version, name=name, path=path, sql=sql, checksum=checksum))
    return files


def apply_migrations_to_connection(conn: Any, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations inside transactions using a DB-API2/psycopg connection."""
    migrations = discover_migrations(directory)
    applied_now: list[str] = []

    with conn.cursor() as cur:
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version     TEXT PRIMARY KEY,
                name        TEXT NOT NULL,
                checksum    TEXT NOT NULL,
                applied_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
    conn.commit()

    with conn.cursor() as cur:
        cur.execute("SELECT version, checksum FROM schema_migrations ORDER BY version")
        existing = {row[0]: row[1] for row in cur.fetchall()}

    for mig in migrations:
        if mig.version in existing:
            if existing[mig.version] != mig.checksum:
                raise RuntimeError(
                    f"Checksum mismatch for already-applied migration {mig.version}_{mig.name}: "
                    f"recorded={existing[mig.version]}, disk={mig.checksum}"
                )
            continue
        with conn.cursor() as cur:
            cur.execute(mig.sql)
            cur.execute(
                "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                (mig.version, mig.name, mig.checksum),
            )
        conn.commit()
        applied_now.append(f"{mig.version}_{mig.name}")

    return applied_now


def run_migrations_cli() -> None:
    """Apply migrations against SUPABASE_DB_URL (requires psycopg)."""
    from dotenv import load_dotenv

    load_dotenv(MIGRATIONS_DIR.parent / ".env", override=False)
    db_url = os.environ.get("SUPABASE_DB_URL")
    if not db_url:
        raise RuntimeError(
            "SUPABASE_DB_URL is not set. Refusing to run migrations without an explicit target database."
        )
    connect_fn = None
    try:
        import psycopg  # type: ignore[import-not-found]

        connect_fn = psycopg.connect
    except ImportError:
        try:
            import psycopg2  # type: ignore[import-not-found]

            connect_fn = psycopg2.connect
        except ImportError as exc:
            raise RuntimeError(
                "psycopg or psycopg2 is required to run SQL migrations directly. "
                "Install with: pip install 'psycopg[binary]'"
            ) from exc

    with connect_fn(db_url) as conn:
        applied = apply_migrations_to_connection(conn)
    if applied:
        print(f"Applied migrations: {', '.join(applied)}")
    else:
        print("Schema is already up to date.")


if __name__ == "__main__":
    run_migrations_cli()
