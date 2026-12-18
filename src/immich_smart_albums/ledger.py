"""Persistent SQLite ledger tracking synced and pre-existing album assets."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable
from urllib.parse import quote

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS added_assets (
    album_key TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    album_id TEXT,
    first_seen_at TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (album_key, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_added_assets_album_key
    ON added_assets (album_key);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    album_key TEXT NOT NULL,
    matched_count INTEGER NOT NULL,
    added_count INTEGER NOT NULL,
    skipped_ledger_count INTEGER NOT NULL,
    skipped_existing_count INTEGER NOT NULL,
    status TEXT NOT NULL,
    error TEXT
);
"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class Ledger:
    """SQLite-backed ledger ensuring removed album assets are never re-added."""

    def __init__(self, db_path: str | Path, *, read_only: bool = False) -> None:
        self.db_path = Path(db_path)
        self.read_only = read_only
        self._conn: sqlite3.Connection | None = None

        if read_only:
            if self.db_path.is_file():
                uri = f"file:{quote(str(self.db_path.resolve()))}?mode=ro"
                self._conn = sqlite3.connect(uri, uri=True, timeout=5.0)
                self._conn.row_factory = sqlite3.Row
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            self._conn.row_factory = sqlite3.Row
            self._configure_and_migrate()

    def _configure_and_migrate(self) -> None:
        assert self._conn is not None
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA busy_timeout=5000;")
        with self._conn:
            self._conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def get_recorded_asset_ids(self, album_key: str) -> set[str]:
        """Return all asset IDs recorded in the ledger for the given album_key."""
        if self._conn is None:
            return set()
        try:
            cur = self._conn.execute(
                "SELECT asset_id FROM added_assets WHERE album_key = ?",
                (album_key,),
            )
            return {row[0] for row in cur.fetchall()}
        except sqlite3.OperationalError as exc:
            if self.read_only and "no such table" in str(exc).lower():
                return set()
            raise

    def record_assets(
        self,
        album_key: str,
        asset_ids: Iterable[str],
        *,
        album_id: str | None,
        source: str,
        seen_at: str | None = None,
    ) -> int:
        """Record asset IDs as having been seen/added for album_key.

        Returns the number of newly inserted rows.
        """
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        ids = list(dict.fromkeys(asset_ids))
        if not ids:
            return 0

        timestamp = seen_at or utc_now_iso()
        before = self._conn.total_changes
        with self._conn:
            self._conn.executemany(
                """
                INSERT OR IGNORE INTO added_assets
                    (album_key, asset_id, album_id, first_seen_at, source)
                VALUES (?, ?, ?, ?, ?)
                """,
                [(album_key, aid, album_id, timestamp, source) for aid in ids],
            )
        return self._conn.total_changes - before

    def record_sync_run(
        self,
        *,
        started_at: str,
        finished_at: str,
        album_key: str,
        matched_count: int,
        added_count: int,
        skipped_ledger_count: int,
        skipped_existing_count: int,
        status: str,
        error: str | None = None,
    ) -> int:
        """Insert a sync run audit record and return its row ID."""
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        with self._conn:
            cur = self._conn.execute(
                """
                INSERT INTO sync_runs (
                    started_at, finished_at, album_key,
                    matched_count, added_count,
                    skipped_ledger_count, skipped_existing_count,
                    status, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    started_at,
                    finished_at,
                    album_key,
                    matched_count,
                    added_count,
                    skipped_ledger_count,
                    skipped_existing_count,
                    status,
                    error,
                ),
            )
            assert cur.lastrowid is not None
            return int(cur.lastrowid)

    def list_sync_runs(self, album_key: str | None = None) -> list[dict[str, object]]:
        """Return sync_runs rows (useful for diagnostics and tests)."""
        if self._conn is None:
            return []
        if album_key is None:
            cur = self._conn.execute("SELECT * FROM sync_runs ORDER BY id ASC")
        else:
            cur = self._conn.execute(
                "SELECT * FROM sync_runs WHERE album_key = ? ORDER BY id ASC",
                (album_key,),
            )
        return [dict(row) for row in cur.fetchall()]

    def verify_read_write(self) -> None:
        """Verify the SQLite database is readable and writable."""
        if self.read_only:
            raise RuntimeError("Cannot verify writability on a read_only Ledger.")
        assert self._conn is not None
        self._conn.execute("SELECT COUNT(*) FROM added_assets").fetchone()
        # Acquire a write lock and roll back immediately to confirm writability
        # without leaving residual rows behind.
        self._conn.execute("BEGIN IMMEDIATE")
        self._conn.execute("ROLLBACK")
