"""
Add phone sync tables and the per-user revision counter.

Usage (from project root):
    python scripts/migrate_sync.py

The API also runs this on startup. This script is the same migration for a
manual run.
"""

from app.database import engine, ensure_sync_schema


def main() -> None:
    if engine.dialect.name != "postgresql":
        raise SystemExit("DATABASE_URL is not a PostgreSQL URL")
    ensure_sync_schema()
    print("Migration complete: sync_revision, sync_changes, client_mutations, devices")


if __name__ == "__main__":
    main()
