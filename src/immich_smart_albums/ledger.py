"""Persistent SQLite storage for smart albums, settings, ledger, and sync history."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import quote

from .config import (
    CURATION_FIELD_NAMES,
    AlbumConfig,
    CurationConfig,
    MatchMode,
    MediaType,
    ScheduleConfig,
    slugify,
    validate_curation_fields,
)

_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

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

CREATE INDEX IF NOT EXISTS idx_sync_runs_album_key_id
    ON sync_runs (album_key, id DESC);

CREATE TABLE IF NOT EXISTS smart_albums (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    album_id TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    create_if_missing INTEGER NOT NULL DEFAULT 1,
    people_json TEXT NOT NULL,
    match_mode TEXT NOT NULL DEFAULT 'any',
    media_type TEXT NOT NULL DEFAULT 'image',
    include_archived INTEGER NOT NULL DEFAULT 0,
    include_hidden INTEGER NOT NULL DEFAULT 0,
    max_age_years REAL DEFAULT 10.0,
    curation_enabled INTEGER NOT NULL DEFAULT 0,
    favorites_only INTEGER NOT NULL DEFAULT 0,
    prioritize_favorites INTEGER NOT NULL DEFAULT 1,
    skip_screenshots INTEGER NOT NULL DEFAULT 1,
    orientation TEXT NOT NULL DEFAULT 'any',
    min_width INTEGER DEFAULT NULL,
    min_height INTEGER DEFAULT NULL,
    prefer_multiple_people INTEGER NOT NULL DEFAULT 1,
    dedup_enabled INTEGER NOT NULL DEFAULT 1,
    burst_window_minutes INTEGER NOT NULL DEFAULT 15,
    similarity_threshold INTEGER NOT NULL DEFAULT 12,
    max_per_cluster INTEGER NOT NULL DEFAULT 1,
    max_per_day INTEGER DEFAULT NULL,
    min_quality_score REAL DEFAULT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS asset_metrics (
    asset_id TEXT PRIMARY KEY,
    dhash TEXT NOT NULL,
    phash TEXT NOT NULL,
    sharpness REAL NOT NULL,
    brightness REAL NOT NULL,
    contrast REAL NOT NULL,
    quality_score REAL NOT NULL,
    computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

_SMART_ALBUMS_MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("curation_enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("favorites_only", "INTEGER NOT NULL DEFAULT 0"),
    ("prioritize_favorites", "INTEGER NOT NULL DEFAULT 1"),
    ("skip_screenshots", "INTEGER NOT NULL DEFAULT 1"),
    ("orientation", "TEXT NOT NULL DEFAULT 'any'"),
    ("min_width", "INTEGER DEFAULT NULL"),
    ("min_height", "INTEGER DEFAULT NULL"),
    ("prefer_multiple_people", "INTEGER NOT NULL DEFAULT 1"),
    ("dedup_enabled", "INTEGER NOT NULL DEFAULT 1"),
    ("burst_window_minutes", "INTEGER NOT NULL DEFAULT 15"),
    ("similarity_threshold", "INTEGER NOT NULL DEFAULT 12"),
    ("max_per_cluster", "INTEGER NOT NULL DEFAULT 1"),
    ("max_per_day", "INTEGER DEFAULT NULL"),
    ("min_quality_score", "REAL DEFAULT NULL"),
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass(frozen=True)
class SmartAlbumRecord:
    key: str
    name: str
    album_id: str | None
    enabled: bool
    create_if_missing: bool
    people: tuple[str, ...]
    match_mode: MatchMode
    media_type: MediaType
    include_archived: bool
    include_hidden: bool
    max_age_years: float | None
    created_at: str
    updated_at: str
    curation: CurationConfig = field(default_factory=CurationConfig)

    def to_album_config(self) -> AlbumConfig:
        return AlbumConfig(
            key=self.key,
            name=self.name,
            people=self.people,
            album_id=self.album_id,
            create_if_missing=self.create_if_missing,
            match=self.match_mode,
            media_type=self.media_type,
            include_archived=self.include_archived,
            include_hidden=self.include_hidden,
            max_age_years=self.max_age_years,
            curation=self.curation,
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "key": self.key,
            "name": self.name,
            "album_id": self.album_id,
            "enabled": self.enabled,
            "create_if_missing": self.create_if_missing,
            "people": list(self.people),
            "match_mode": self.match_mode,
            "media_type": self.media_type,
            "include_archived": self.include_archived,
            "include_hidden": self.include_hidden,
            "max_age_years": self.max_age_years,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        data.update(self.curation.to_dict())
        return data


@dataclass(frozen=True)
class AppSettings:
    schedule_enabled: bool = True
    schedule_time: str = "03:00"
    run_on_startup: bool = False

    def to_schedule_config(self) -> ScheduleConfig:
        return ScheduleConfig(
            time=self.schedule_time,
            interval_minutes=None,
            run_on_startup=self.run_on_startup,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schedule_enabled": self.schedule_enabled,
            "schedule_time": self.schedule_time,
            "run_on_startup": self.run_on_startup,
        }


def _row_to_smart_album(row: sqlite3.Row) -> SmartAlbumRecord:
    cols = set(row.keys())
    raw_people = json.loads(str(row["people_json"]))
    people = tuple(str(p) for p in raw_people)
    raw_max_age = row["max_age_years"]

    def _col(name: str, default: Any) -> Any:
        return row[name] if name in cols else default

    raw_min_w = _col("min_width", None)
    raw_min_h = _col("min_height", None)
    raw_max_day = _col("max_per_day", None)
    raw_min_q = _col("min_quality_score", None)
    curation = CurationConfig(
        curation_enabled=bool(_col("curation_enabled", 0)),
        favorites_only=bool(_col("favorites_only", 0)),
        prioritize_favorites=bool(_col("prioritize_favorites", 1)),
        skip_screenshots=bool(_col("skip_screenshots", 1)),
        orientation=str(_col("orientation", "any") or "any"),  # type: ignore[arg-type]
        min_width=int(raw_min_w) if raw_min_w is not None else None,
        min_height=int(raw_min_h) if raw_min_h is not None else None,
        prefer_multiple_people=bool(_col("prefer_multiple_people", 1)),
        dedup_enabled=bool(_col("dedup_enabled", 1)),
        burst_window_minutes=int(_col("burst_window_minutes", 15) or 15),
        similarity_threshold=int(
            12
            if _col("similarity_threshold", None) is None
            else _col("similarity_threshold", 12)
        ),
        max_per_cluster=int(_col("max_per_cluster", 1) or 1),
        max_per_day=int(raw_max_day) if raw_max_day is not None else None,
        min_quality_score=float(raw_min_q) if raw_min_q is not None else None,
    )

    return SmartAlbumRecord(
        key=str(row["key"]),
        name=str(row["name"]),
        album_id=str(row["album_id"]) if row["album_id"] else None,
        enabled=bool(row["enabled"]),
        create_if_missing=bool(row["create_if_missing"]),
        people=people,
        match_mode=str(row["match_mode"]),  # type: ignore[arg-type]
        media_type=str(row["media_type"]),  # type: ignore[arg-type]
        include_archived=bool(row["include_archived"]),
        include_hidden=bool(row["include_hidden"]),
        max_age_years=float(raw_max_age) if raw_max_age is not None else None,
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
        curation=curation,
    )


def validate_album_fields(
    *,
    name: Any,
    people: Any,
    album_id: Any = None,
    enabled: Any = True,
    create_if_missing: Any = True,
    match_mode: Any = "any",
    media_type: Any = "image",
    include_archived: Any = False,
    include_hidden: Any = False,
    max_age_years: Any = 10.0,
    curation: Mapping[str, Any] | CurationConfig | None = None,
    **extra_curation: Any,
) -> dict[str, Any]:
    """Validate and normalize smart-album rule fields from API or UI input."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Album name is required.")
    clean_name = name.strip()

    clean_album_id: str | None = None
    if album_id is not None and str(album_id).strip():
        clean_album_id = str(album_id).strip()

    if not isinstance(people, list) or not people:
        raise ValueError("Select at least one person.")
    clean_people: list[str] = []
    seen_people: set[str] = set()
    for entry in people:
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError("Every person entry must be a non-empty string.")
        val = entry.strip()
        low = val.lower()
        if low not in seen_people:
            seen_people.add(low)
            clean_people.append(val)

    clean_match = str(match_mode or "any").strip().lower()
    if clean_match not in ("any", "all"):
        raise ValueError("match_mode must be 'any' or 'all'.")

    clean_media = str(media_type or "image").strip().lower()
    if clean_media not in ("image", "video", "all"):
        raise ValueError("media_type must be 'image', 'video', or 'all'.")

    for field_name, raw_bool in (
        ("enabled", enabled),
        ("create_if_missing", create_if_missing),
        ("include_archived", include_archived),
        ("include_hidden", include_hidden),
    ):
        if not isinstance(raw_bool, bool):
            raise ValueError(f"{field_name} must be a boolean.")

    clean_max_age: float | None
    if max_age_years is None or max_age_years == "":
        clean_max_age = None
    elif isinstance(max_age_years, bool):
        raise ValueError("max_age_years must be a positive number or null.")
    else:
        try:
            parsed = float(max_age_years)
        except (TypeError, ValueError) as exc:
            raise ValueError("max_age_years must be a positive number or null.") from exc
        if parsed <= 0:
            raise ValueError("max_age_years must be greater than 0 or null.")
        clean_max_age = parsed

    curation_map: dict[str, Any] = {}
    if isinstance(curation, CurationConfig):
        curation_map.update(curation.to_dict())
    elif isinstance(curation, Mapping):
        for k, v in curation.items():
            if k == "enabled":
                curation_map["curation_enabled"] = v
            else:
                curation_map[k] = v
    elif curation is not None:
        raise ValueError("curation must be an object.")

    for k, v in extra_curation.items():
        if k in CURATION_FIELD_NAMES:
            curation_map[k] = v

    clean_curation = validate_curation_fields(curation_map, context="curation")

    return {
        "name": clean_name,
        "album_id": clean_album_id,
        "enabled": enabled,
        "create_if_missing": create_if_missing,
        "people": tuple(clean_people),
        "match_mode": clean_match,
        "media_type": clean_media,
        "include_archived": include_archived,
        "include_hidden": include_hidden,
        "max_age_years": clean_max_age,
        "curation": clean_curation,
    }


def _parse_bool_str(raw: str, default: bool) -> bool:
    low = raw.strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return default


class Ledger:
    """SQLite-backed store for smart-album rules, settings, ledger, and sync history."""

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
            existing_cols = {
                str(row["name"])
                for row in self._conn.execute("PRAGMA table_info(smart_albums)").fetchall()
            }
            for col_name, col_def in _SMART_ALBUMS_MIGRATIONS:
                if col_name not in existing_cols:
                    self._conn.execute(
                        f"ALTER TABLE smart_albums ADD COLUMN {col_name} {col_def}"
                    )

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> Ledger:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # ------------------------------------------------------------------
    # Ledger (added_assets)
    # ------------------------------------------------------------------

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

    def get_tracked_counts(self) -> dict[str, int]:
        """Return tracked asset counts grouped by album_key."""
        if self._conn is None:
            return {}
        try:
            cur = self._conn.execute(
                "SELECT album_key, COUNT(*) AS cnt FROM added_assets GROUP BY album_key"
            )
            return {str(row["album_key"]): int(row["cnt"]) for row in cur.fetchall()}
        except sqlite3.OperationalError as exc:
            if self.read_only and "no such table" in str(exc).lower():
                return {}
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
        """Record asset IDs as having been seen/added for album_key."""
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

    def reset_album_ledger(self, album_key: str) -> int:
        """Delete all ledger entries for album_key and return the removed count."""
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        with self._conn:
            cur = self._conn.execute(
                "DELETE FROM added_assets WHERE album_key = ?",
                (album_key,),
            )
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Sync runs history
    # ------------------------------------------------------------------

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

    def list_sync_runs(
        self,
        album_key: str | None = None,
        *,
        limit: int | None = None,
        newest_first: bool = False,
    ) -> list[dict[str, object]]:
        """Return sync_runs rows."""
        if self._conn is None:
            return []
        order = "DESC" if newest_first else "ASC"
        params: list[object] = []
        sql = "SELECT * FROM sync_runs"
        if album_key is not None:
            sql += " WHERE album_key = ?"
            params.append(album_key)
        sql += f" ORDER BY id {order}"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        cur = self._conn.execute(sql, params)
        return [dict(row) for row in cur.fetchall()]

    def get_latest_sync_runs(self) -> dict[str, dict[str, object]]:
        """Return the most recent sync_runs row per album_key."""
        if self._conn is None:
            return {}
        cur = self._conn.execute(
            """
            SELECT sr.*
            FROM sync_runs sr
            INNER JOIN (
                SELECT album_key, MAX(id) AS max_id
                FROM sync_runs
                GROUP BY album_key
            ) latest
              ON sr.id = latest.max_id
            """
        )
        return {str(row["album_key"]): dict(row) for row in cur.fetchall()}

    # ------------------------------------------------------------------
    # Smart albums CRUD (web UI / DB-backed config)
    # ------------------------------------------------------------------

    def list_smart_albums(self) -> list[SmartAlbumRecord]:
        if self._conn is None:
            return []
        try:
            cur = self._conn.execute(
                "SELECT * FROM smart_albums ORDER BY created_at ASC, key ASC"
            )
            return [_row_to_smart_album(row) for row in cur.fetchall()]
        except sqlite3.OperationalError as exc:
            if self.read_only and "no such table" in str(exc).lower():
                return []
            raise

    def get_smart_album(self, key: str) -> SmartAlbumRecord | None:
        if self._conn is None:
            return None
        cur = self._conn.execute("SELECT * FROM smart_albums WHERE key = ?", (key,))
        row = cur.fetchone()
        return _row_to_smart_album(row) if row is not None else None

    def _allocate_unique_key(self, name: str, explicit_key: str | None) -> str:
        assert self._conn is not None
        if explicit_key is not None and explicit_key.strip():
            key = slugify(explicit_key)
            exists = self._conn.execute(
                "SELECT 1 FROM smart_albums WHERE key = ?", (key,)
            ).fetchone()
            if exists:
                raise ValueError(f"A smart album with key {key!r} already exists.")
            return key

        base = slugify(name)
        candidate = base
        suffix = 2
        while (
            self._conn.execute(
                "SELECT 1 FROM smart_albums WHERE key = ?", (candidate,)
            ).fetchone()
            is not None
        ):
            candidate = f"{base}-{suffix}"
            suffix += 1
        return candidate

    def create_smart_album(
        self,
        *,
        name: str,
        people: Sequence[str],
        key: str | None = None,
        album_id: str | None = None,
        enabled: bool = True,
        create_if_missing: bool = True,
        match_mode: MatchMode = "any",
        media_type: MediaType = "image",
        include_archived: bool = False,
        include_hidden: bool = False,
        max_age_years: float | None = 10.0,
        curation: Mapping[str, Any] | CurationConfig | None = None,
        **extra_curation: Any,
    ) -> SmartAlbumRecord:
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        validated = validate_album_fields(
            name=name,
            people=list(people),
            album_id=album_id,
            enabled=enabled,
            create_if_missing=create_if_missing,
            match_mode=match_mode,
            media_type=media_type,
            include_archived=include_archived,
            include_hidden=include_hidden,
            max_age_years=max_age_years,
            curation=curation,
            **extra_curation,
        )
        cur_cfg: CurationConfig = validated["curation"]
        album_key = self._allocate_unique_key(validated["name"], key)
        now_iso = utc_now_iso()

        with self._conn:
            self._conn.execute(
                """
                INSERT INTO smart_albums (
                    key, name, album_id, enabled, create_if_missing,
                    people_json, match_mode, media_type,
                    include_archived, include_hidden, max_age_years,
                    curation_enabled, favorites_only, prioritize_favorites,
                    skip_screenshots, orientation, min_width, min_height,
                    prefer_multiple_people, dedup_enabled, burst_window_minutes,
                    similarity_threshold, max_per_cluster, max_per_day,
                    min_quality_score,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?
                )
                """,
                (
                    album_key,
                    validated["name"],
                    validated["album_id"],
                    int(validated["enabled"]),
                    int(validated["create_if_missing"]),
                    json.dumps(list(validated["people"])),
                    validated["match_mode"],
                    validated["media_type"],
                    int(validated["include_archived"]),
                    int(validated["include_hidden"]),
                    validated["max_age_years"],
                    int(cur_cfg.curation_enabled),
                    int(cur_cfg.favorites_only),
                    int(cur_cfg.prioritize_favorites),
                    int(cur_cfg.skip_screenshots),
                    cur_cfg.orientation,
                    cur_cfg.min_width,
                    cur_cfg.min_height,
                    int(cur_cfg.prefer_multiple_people),
                    int(cur_cfg.dedup_enabled),
                    cur_cfg.burst_window_minutes,
                    cur_cfg.similarity_threshold,
                    cur_cfg.max_per_cluster,
                    cur_cfg.max_per_day,
                    cur_cfg.min_quality_score,
                    now_iso,
                    now_iso,
                ),
            )
        rec = self.get_smart_album(album_key)
        assert rec is not None
        return rec

    def update_smart_album(
        self,
        key: str,
        *,
        name: str | None = None,
        people: Sequence[str] | None = None,
        album_id: str | None = ...,  # type: ignore[assignment]
        enabled: bool | None = None,
        create_if_missing: bool | None = None,
        match_mode: MatchMode | None = None,
        media_type: MediaType | None = None,
        include_archived: bool | None = None,
        include_hidden: bool | None = None,
        max_age_years: float | None = ...,  # type: ignore[assignment]
        curation: Mapping[str, Any] | CurationConfig | None = None,
        **extra_curation: Any,
    ) -> SmartAlbumRecord:
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        existing = self.get_smart_album(key)
        if existing is None:
            raise KeyError(f"Smart album {key!r} not found.")

        merged_curation: dict[str, Any] = existing.curation.to_dict()
        if isinstance(curation, CurationConfig):
            merged_curation.update(curation.to_dict())
        elif isinstance(curation, Mapping):
            for ck, cv in curation.items():
                if ck == "enabled":
                    merged_curation["curation_enabled"] = cv
                else:
                    merged_curation[ck] = cv
        elif curation is not None:
            raise ValueError("curation must be an object.")
        for ck, cv in extra_curation.items():
            if ck in CURATION_FIELD_NAMES:
                merged_curation[ck] = cv

        validated = validate_album_fields(
            name=existing.name if name is None else name,
            people=list(existing.people) if people is None else list(people),
            album_id=existing.album_id if album_id is ... else album_id,
            enabled=existing.enabled if enabled is None else enabled,
            create_if_missing=(
                existing.create_if_missing
                if create_if_missing is None
                else create_if_missing
            ),
            match_mode=existing.match_mode if match_mode is None else match_mode,
            media_type=existing.media_type if media_type is None else media_type,
            include_archived=(
                existing.include_archived
                if include_archived is None
                else include_archived
            ),
            include_hidden=(
                existing.include_hidden
                if include_hidden is None
                else include_hidden
            ),
            max_age_years=(
                existing.max_age_years if max_age_years is ... else max_age_years
            ),
            curation=merged_curation,
        )
        cur_cfg: CurationConfig = validated["curation"]
        now_iso = utc_now_iso()

        with self._conn:
            self._conn.execute(
                """
                UPDATE smart_albums
                SET name = ?,
                    album_id = ?,
                    enabled = ?,
                    create_if_missing = ?,
                    people_json = ?,
                    match_mode = ?,
                    media_type = ?,
                    include_archived = ?,
                    include_hidden = ?,
                    max_age_years = ?,
                    curation_enabled = ?,
                    favorites_only = ?,
                    prioritize_favorites = ?,
                    skip_screenshots = ?,
                    orientation = ?,
                    min_width = ?,
                    min_height = ?,
                    prefer_multiple_people = ?,
                    dedup_enabled = ?,
                    burst_window_minutes = ?,
                    similarity_threshold = ?,
                    max_per_cluster = ?,
                    max_per_day = ?,
                    min_quality_score = ?,
                    updated_at = ?
                WHERE key = ?
                """,
                (
                    validated["name"],
                    validated["album_id"],
                    int(validated["enabled"]),
                    int(validated["create_if_missing"]),
                    json.dumps(list(validated["people"])),
                    validated["match_mode"],
                    validated["media_type"],
                    int(validated["include_archived"]),
                    int(validated["include_hidden"]),
                    validated["max_age_years"],
                    int(cur_cfg.curation_enabled),
                    int(cur_cfg.favorites_only),
                    int(cur_cfg.prioritize_favorites),
                    int(cur_cfg.skip_screenshots),
                    cur_cfg.orientation,
                    cur_cfg.min_width,
                    cur_cfg.min_height,
                    int(cur_cfg.prefer_multiple_people),
                    int(cur_cfg.dedup_enabled),
                    cur_cfg.burst_window_minutes,
                    cur_cfg.similarity_threshold,
                    cur_cfg.max_per_cluster,
                    cur_cfg.max_per_day,
                    cur_cfg.min_quality_score,
                    now_iso,
                    key,
                ),
            )
        rec = self.get_smart_album(key)
        assert rec is not None
        return rec

    def delete_smart_album(self, key: str, *, clear_ledger: bool = False) -> bool:
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        with self._conn:
            cur = self._conn.execute("DELETE FROM smart_albums WHERE key = ?", (key,))
            deleted = cur.rowcount > 0
            if deleted and clear_ledger:
                self._conn.execute(
                    "DELETE FROM added_assets WHERE album_key = ?", (key,)
                )
        return deleted

    def import_albums_if_empty(
        self,
        albums: Sequence[AlbumConfig],
        schedule: ScheduleConfig | None = None,
    ) -> int:
        """Import YAML-defined albums into SQLite if smart_albums is empty."""
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        existing_count = self._conn.execute(
            "SELECT COUNT(*) FROM smart_albums"
        ).fetchone()[0]
        if existing_count > 0:
            return 0

        imported = 0
        for album in albums:
            self.create_smart_album(
                key=album.key,
                name=album.name,
                album_id=album.album_id,
                enabled=True,
                create_if_missing=album.create_if_missing,
                people=album.people,
                match_mode=album.match,
                media_type=album.media_type,
                include_archived=album.include_archived,
                include_hidden=album.include_hidden,
                max_age_years=album.max_age_years,
                curation=album.curation,
            )
            imported += 1

        if schedule is not None:
            settings_count = self._conn.execute(
                "SELECT COUNT(*) FROM app_settings"
            ).fetchone()[0]
            if settings_count == 0:
                self.update_app_settings(
                    schedule_enabled=True,
                    schedule_time=schedule.time or "03:00",
                    run_on_startup=schedule.run_on_startup,
                )

        return imported

    # ------------------------------------------------------------------
    # App settings (schedule)
    # ------------------------------------------------------------------

    def get_app_settings(self) -> AppSettings:
        if self._conn is None:
            return AppSettings()
        try:
            cur = self._conn.execute("SELECT key, value FROM app_settings")
            raw = {str(row["key"]): str(row["value"]) for row in cur.fetchall()}
        except sqlite3.OperationalError as exc:
            if self.read_only and "no such table" in str(exc).lower():
                return AppSettings()
            raise

        schedule_enabled = _parse_bool_str(
            raw.get("schedule_enabled", "true"), True
        )
        schedule_time = raw.get("schedule_time", "03:00")
        if not _TIME_RE.match(schedule_time):
            schedule_time = "03:00"
        run_on_startup = _parse_bool_str(raw.get("run_on_startup", "false"), False)
        return AppSettings(
            schedule_enabled=schedule_enabled,
            schedule_time=schedule_time,
            run_on_startup=run_on_startup,
        )

    def update_app_settings(
        self,
        *,
        schedule_enabled: bool | None = None,
        schedule_time: str | None = None,
        run_on_startup: bool | None = None,
    ) -> AppSettings:
        if self.read_only:
            raise RuntimeError("Cannot write to Ledger opened in read_only mode.")
        assert self._conn is not None

        current = self.get_app_settings()
        new_enabled = (
            current.schedule_enabled if schedule_enabled is None else schedule_enabled
        )
        if not isinstance(new_enabled, bool):
            raise ValueError("schedule_enabled must be a boolean.")

        new_time = current.schedule_time if schedule_time is None else schedule_time
        if not isinstance(new_time, str) or not _TIME_RE.match(new_time.strip()):
            raise ValueError("schedule_time must be in 24-hour HH:MM format (e.g. '03:00').")
        new_time = new_time.strip()

        new_startup = (
            current.run_on_startup if run_on_startup is None else run_on_startup
        )
        if not isinstance(new_startup, bool):
            raise ValueError("run_on_startup must be a boolean.")

        now_iso = utc_now_iso()
        entries = [
            ("schedule_enabled", "true" if new_enabled else "false", now_iso),
            ("schedule_time", new_time, now_iso),
            ("run_on_startup", "true" if new_startup else "false", now_iso),
        ]
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                entries,
            )
        return AppSettings(
            schedule_enabled=new_enabled,
            schedule_time=new_time,
            run_on_startup=new_startup,
        )

    # ------------------------------------------------------------------
    # Asset visual metrics cache (asset_metrics)
    # ------------------------------------------------------------------

    def get_asset_metrics_bulk(
        self, asset_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """Fetch cached perceptual hash and quality metrics for the given asset IDs."""
        if self._conn is None or not asset_ids:
            return {}
        unique_ids = list(dict.fromkeys(asset_ids))
        out: dict[str, dict[str, Any]] = {}
        chunk_size = 500
        try:
            for start in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                cur = self._conn.execute(
                    f"""
                    SELECT asset_id, dhash, phash, sharpness, brightness,
                           contrast, quality_score, computed_at
                    FROM asset_metrics
                    WHERE asset_id IN ({placeholders})
                    """,
                    chunk,
                )
                for row in cur.fetchall():
                    out[str(row["asset_id"])] = {
                        "asset_id": str(row["asset_id"]),
                        "dhash": str(row["dhash"]),
                        "phash": str(row["phash"]),
                        "sharpness": float(row["sharpness"]),
                        "brightness": float(row["brightness"]),
                        "contrast": float(row["contrast"]),
                        "quality_score": float(row["quality_score"]),
                        "computed_at": str(row["computed_at"]),
                    }
        except sqlite3.OperationalError as exc:
            if self.read_only and "no such table" in str(exc).lower():
                return {}
            raise
        return out

    def save_asset_metrics_bulk(
        self, records: Sequence[Mapping[str, Any]]
    ) -> int:
        """Upsert computed asset metrics rows into SQLite."""
        if self.read_only:
            return 0
        if not records:
            return 0
        assert self._conn is not None
        rows = [
            (
                str(r["asset_id"]),
                str(r["dhash"]),
                str(r["phash"]),
                float(r["sharpness"]),
                float(r["brightness"]),
                float(r["contrast"]),
                float(r["quality_score"]),
                str(r.get("computed_at") or utc_now_iso()),
            )
            for r in records
        ]
        with self._conn:
            self._conn.executemany(
                """
                INSERT INTO asset_metrics (
                    asset_id, dhash, phash, sharpness, brightness,
                    contrast, quality_score, computed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(asset_id) DO UPDATE SET
                    dhash = excluded.dhash,
                    phash = excluded.phash,
                    sharpness = excluded.sharpness,
                    brightness = excluded.brightness,
                    contrast = excluded.contrast,
                    quality_score = excluded.quality_score,
                    computed_at = excluded.computed_at
                """,
                rows,
            )
        return len(rows)

    def get_asset_metrics_count(self) -> int:
        if self._conn is None:
            return 0
        try:
            row = self._conn.execute("SELECT COUNT(*) FROM asset_metrics").fetchone()
            return int(row[0]) if row else 0
        except sqlite3.OperationalError as exc:
            if self.read_only and "no such table" in str(exc).lower():
                return 0
            raise

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------

    def verify_read_write(self) -> None:
        """Verify the SQLite database is readable and writable."""
        if self.read_only:
            raise RuntimeError("Cannot verify writability on a read_only Ledger.")
        assert self._conn is not None
        self._conn.execute("SELECT COUNT(*) FROM added_assets").fetchone()
        self._conn.execute("SELECT COUNT(*) FROM smart_albums").fetchone()
        self._conn.execute("BEGIN IMMEDIATE")
        self._conn.execute("ROLLBACK")
