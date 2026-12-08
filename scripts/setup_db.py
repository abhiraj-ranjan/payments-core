"""Create the database (if missing) and load db/schema.sql.

  python scripts/setup_db.py            # create if missing, then load schema
  python scripts/setup_db.py --reset    # drop everything first
"""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import psycopg
from psycopg import sql

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from payments_core.config import load_config  # noqa: E402

SCHEMA = Path(__file__).resolve().parents[1] / "db" / "schema.sql"


def main() -> None:
    reset = "--reset" in sys.argv
    config = load_config()
    url = urlparse(config.database_url)
    db_name = url.path.lstrip("/")
    admin_url = urlunparse(url._replace(path="/postgres"))

    with psycopg.connect(admin_url, autocommit=True) as admin:
        if reset:
            admin.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))
            print(f"dropped database {db_name}")
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (db_name,)).fetchone()
        if not exists:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
            print(f"created database {db_name}")

    with psycopg.connect(config.database_url, autocommit=True) as conn:
        has_schema = conn.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name = 'accounts'"
        ).fetchone()
        if has_schema:
            print("schema already present (use --reset to recreate)")
        else:
            conn.execute(SCHEMA.read_text())
            print("schema loaded")


if __name__ == "__main__":
    main()
