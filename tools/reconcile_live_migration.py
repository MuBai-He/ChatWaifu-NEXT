"""Adopt the early production GPT-Live migration at its mainline number."""

from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

_PREVIEW_CHECKSUM = "5196762b54464112787ce06656b8b965bc81e5857d5bc342712a1860f8c8bc98"
_PREVIEW_VERSION = 50
_LIVE_VERSION = 52
_LIVE_COLUMNS = {
    "live_voice": ("TEXT", 1, "'marin'"),
    "live_responses_model": ("TEXT", 1, "'gpt-6-luna'"),
    "live_egress_consent": ("INTEGER", 1, "0"),
}


def reconcile(database: Path) -> bool:
    connection = sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True)
    try:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            preview = connection.execute(
                "SELECT checksum FROM schema_migrations WHERE version = ?", (_PREVIEW_VERSION,)
            ).fetchone()
            if preview != (_PREVIEW_CHECKSUM,):
                return False

            installed = connection.execute(
                "SELECT 1 FROM schema_migrations WHERE version = ?", (_LIVE_VERSION,)
            ).fetchone()
            columns = {
                str(row[1]): (row[2], row[3], row[4])
                for row in connection.execute("PRAGMA table_info(realtime_configurations)")
            }
            if installed or any(columns.get(name) != spec for name, spec in _LIVE_COLUMNS.items()):
                raise ValueError("The early GPT-Live migration does not match the expected schema")

            connection.execute(
                "UPDATE schema_migrations SET version = ? WHERE version = ? AND checksum = ?",
                (_LIVE_VERSION, _PREVIEW_VERSION, _PREVIEW_CHECKSUM),
            )
            return True
    finally:
        connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    args = parser.parse_args()
    if reconcile(args.database):
        print("Adopted GPT-Live migration 50 as 52.")
    else:
        print("No early GPT-Live migration to adopt.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
