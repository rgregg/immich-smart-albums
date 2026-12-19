"""Smart album synchronization engine."""

from __future__ import annotations

import calendar
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Sequence

from .config import AlbumConfig, AppConfig
from .curation import ProgressCallback, curate_assets
from .immich import ImmichClient
from .ledger import Ledger, utc_now_iso

logger = logging.getLogger(__name__)


class SyncError(RuntimeError):
    """Raised when an album sync fails due to configuration or API mismatches."""


@dataclass(frozen=True)
class ResolvedPerson:
    id: str
    name: str
    input_value: str


@dataclass
class AlbumSyncResult:
    album_key: str
    album_name: str
    album_id: str | None = None
    album_existed: bool = False
    would_create: bool = False
    created_album: bool = False
    dry_run: bool = False
    curation_enabled: bool = False
    matched_count: int = 0
    filtered_metadata_count: int = 0
    filtered_quality_count: int = 0
    collapsed_similar_count: int = 0
    capped_daily_count: int = 0
    selected_count: int = 0
    seeded_existing_count: int = 0
    skipped_existing_count: int = 0
    skipped_ledger_count: int = 0
    candidate_add_count: int = 0
    added_count: int = 0
    failed_add_count: int = 0
    oldest_addition_at: str | None = None
    newest_addition_at: str | None = None
    status: str = "ok"
    error: str | None = None
    failed_assets: list[tuple[str, str]] = field(default_factory=list)
    sample_new_assets: list[dict[str, Any]] = field(default_factory=list)
    sample_clusters: list[dict[str, Any]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and self.error is None

    def to_dict(self) -> dict[str, Any]:
        return {
            "album_key": self.album_key,
            "album_name": self.album_name,
            "album_id": self.album_id,
            "album_existed": self.album_existed,
            "would_create": self.would_create,
            "created_album": self.created_album,
            "dry_run": self.dry_run,
            "curation_enabled": self.curation_enabled,
            "matched_count": self.matched_count,
            "filtered_metadata_count": self.filtered_metadata_count,
            "filtered_quality_count": self.filtered_quality_count,
            "collapsed_similar_count": self.collapsed_similar_count,
            "capped_daily_count": self.capped_daily_count,
            "selected_count": self.selected_count,
            "seeded_existing_count": self.seeded_existing_count,
            "already_in_album_count": self.skipped_existing_count,
            "skipped_existing_count": self.skipped_existing_count,
            "skipped_ledger_count": self.skipped_ledger_count,
            "new_to_add_count": self.candidate_add_count,
            "candidate_add_count": self.candidate_add_count,
            "added_count": self.added_count,
            "failed_add_count": self.failed_add_count,
            "oldest_new_date": self.oldest_addition_at,
            "newest_new_date": self.newest_addition_at,
            "oldest_addition_at": self.oldest_addition_at,
            "newest_addition_at": self.newest_addition_at,
            "sample_new_assets": list(self.sample_new_assets),
            "sample_clusters": list(self.sample_clusters),
            "status": self.status,
            "error": self.error,
        }


@dataclass
class RebuildAlbumResult:
    album_key: str
    album_name: str
    album_id: str | None
    removed_from_album_count: int
    cleared_ledger_count: int
    sync_result: AlbumSyncResult

    @property
    def ok(self) -> bool:
        return self.sync_result.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "album_key": self.album_key,
            "album_name": self.album_name,
            "album_id": self.album_id or self.sync_result.album_id,
            "removed_from_album_count": self.removed_from_album_count,
            "cleared_ledger_count": self.cleared_ledger_count,
            "result": self.sync_result.to_dict(),
        }


def subtract_years_utc(now: datetime, years: float) -> datetime:
    """Subtract `years` from a UTC datetime, safely clamping Feb 29 on non-leap years."""
    if now.tzinfo is None:
        utc_now = now.replace(tzinfo=timezone.utc)
    else:
        utc_now = now.astimezone(timezone.utc)

    whole_years = int(years)
    frac_years = years - whole_years

    target_year = utc_now.year - whole_years
    max_day = calendar.monthrange(target_year, utc_now.month)[1]
    clamped_day = min(utc_now.day, max_day)
    result = utc_now.replace(year=target_year, day=clamped_day)

    if frac_years > 0:
        result = result - timedelta(days=frac_years * 365.25)

    return result


def format_immich_utc(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def parse_asset_datetime(asset: dict[str, Any]) -> datetime | None:
    """Extract an asset's capture/creation timestamp as a timezone-aware UTC datetime."""
    for field_name in ("fileCreatedAt", "localDateTime", "createdAt"):
        raw = asset.get(field_name)
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            dt = datetime.fromisoformat(raw.strip())
        except ValueError:
            continue
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def _is_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
        return True
    except ValueError:
        return False


def resolve_people(
    client: ImmichClient,
    configured_people: Sequence[str],
    all_people: list[dict[str, Any]] | None = None,
) -> list[ResolvedPerson]:
    """Resolve configured person names or UUIDs to Immich person records."""
    people = client.list_people(with_hidden=False) if all_people is None else all_people
    by_id: dict[str, dict[str, Any]] = {
        str(p["id"]).lower(): p for p in people if p.get("id")
    }
    by_name: dict[str, list[dict[str, Any]]] = {}
    for person in people:
        if person.get("isHidden"):
            continue
        raw_name = person.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            key = raw_name.strip().casefold()
            by_name.setdefault(key, []).append(person)

    resolved: list[ResolvedPerson] = []
    seen_ids: set[str] = set()

    for entry in configured_people:
        cleaned = entry.strip()
        if _is_uuid(cleaned):
            person = by_id.get(cleaned.lower())
            if person is None:
                person = client.get_person(cleaned)
            if person is None or not person.get("id"):
                raise SyncError(
                    f"Configured person UUID {cleaned!r} was not found in Immich."
                )
            pid = str(person["id"])
            if pid not in seen_ids:
                seen_ids.add(pid)
                resolved.append(
                    ResolvedPerson(
                        id=pid,
                        name=str(person.get("name") or pid),
                        input_value=cleaned,
                    )
                )
            continue

        matches = by_name.get(cleaned.casefold(), [])
        if not matches:
            raise SyncError(
                f"Configured person {cleaned!r} did not match any non-hidden named person "
                "in Immich. Run with --list-people to check exact names or use a person UUID."
            )
        if len(matches) > 1:
            ids_str = ", ".join(str(m.get("id")) for m in matches)
            raise SyncError(
                f"Configured person {cleaned!r} matched {len(matches)} non-hidden people "
                f"(IDs: {ids_str}). Specify the person UUID in config.yaml to disambiguate."
            )

        match = matches[0]
        pid = str(match["id"])
        if pid not in seen_ids:
            seen_ids.add(pid)
            resolved.append(
                ResolvedPerson(
                    id=pid,
                    name=str(match.get("name") or cleaned),
                    input_value=cleaned,
                )
            )

    return resolved


def asset_matches_criteria(
    asset: dict[str, Any],
    album_cfg: AlbumConfig,
    cutoff: datetime | None,
) -> bool:
    """Defense-in-depth client-side filtering for Immich metadata search results."""
    if not asset.get("id"):
        return False

    # Always skip trashed assets.
    if asset.get("isTrashed") is True:
        return False

    # Media type filter.
    asset_type = str(asset.get("type") or "").upper()
    if album_cfg.media_type == "image" and asset_type != "IMAGE":
        return False
    if album_cfg.media_type == "video" and asset_type != "VIDEO":
        return False

    # Visibility & archive/hidden checks.
    raw_vis = asset.get("visibility")
    vis = raw_vis.lower() if isinstance(raw_vis, str) else None
    is_archived = bool(asset.get("isArchived")) or vis == "archive"

    if not album_cfg.include_archived and is_archived:
        return False

    if not album_cfg.include_hidden:
        allowed_vis = {None, "timeline"}
        if album_cfg.include_archived:
            allowed_vis.add("archive")
        if vis not in allowed_vis:
            return False

    # Rolling age cutoff check.
    if cutoff is not None:
        asset_dt = parse_asset_datetime(asset)
        if asset_dt is not None and asset_dt < cutoff:
            return False

    return True


def search_matching_assets_with_people(
    client: ImmichClient,
    album_cfg: AlbumConfig,
    person_ids: Sequence[str],
    cutoff: datetime | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]]]:
    """Query Immich metadata search and return matching assets and matched person sets."""
    base_payload: dict[str, Any] = {
        "withExif": True,
        "withPeople": True,
    }
    if album_cfg.media_type == "image":
        base_payload["type"] = "IMAGE"
    elif album_cfg.media_type == "video":
        base_payload["type"] = "VIDEO"

    if cutoff is not None:
        base_payload["takenAfter"] = format_immich_utc(cutoff)

    # Immich v3.x ignores `isArchived`/`withArchived` in /api/search/metadata and
    # returns both `timeline` and `archive` unless `visibility` is specified.
    if not album_cfg.include_archived and not album_cfg.include_hidden:
        visibility_queries: list[str | None] = ["timeline"]
    elif album_cfg.include_archived and not album_cfg.include_hidden:
        visibility_queries = [None]
    elif not album_cfg.include_archived and album_cfg.include_hidden:
        visibility_queries = ["timeline", "hidden"]
    else:
        visibility_queries = [None, "hidden"]

    # Immich treats multiple personIds as logical AND.
    if album_cfg.match == "all":
        person_queries: list[list[str]] = [list(person_ids)]
    else:
        person_queries = [[pid] for pid in person_ids]

    matched: dict[str, dict[str, Any]] = {}
    matched_people: dict[str, set[str]] = {}
    for pids in person_queries:
        for vis in visibility_queries:
            payload = dict(base_payload)
            payload["personIds"] = pids
            if vis is not None:
                payload["visibility"] = vis

            items = client.search_metadata(payload)
            for asset in items:
                if asset_matches_criteria(asset, album_cfg, cutoff):
                    aid = str(asset["id"])
                    matched[aid] = asset
                    matched_people.setdefault(aid, set()).update(pids)

    return matched, matched_people


def search_matching_assets(
    client: ImmichClient,
    album_cfg: AlbumConfig,
    person_ids: Sequence[str],
    cutoff: datetime | None,
) -> dict[str, dict[str, Any]]:
    """Query Immich metadata search and return deduplicated matching assets by ID."""
    matched, _ = search_matching_assets_with_people(client, album_cfg, person_ids, cutoff)
    return matched


def _find_target_album(
    client: ImmichClient,
    album_cfg: AlbumConfig,
    all_albums: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if album_cfg.album_id:
        for album in all_albums:
            if album.get("id") == album_cfg.album_id:
                return album
        fetched = client.get_album(album_cfg.album_id)
        if fetched is None:
            raise SyncError(
                f"Configured album_id {album_cfg.album_id!r} for {album_cfg.name!r} "
                "was not found in Immich."
            )
        return fetched

    matches = [a for a in all_albums if a.get("albumName") == album_cfg.name]
    if len(matches) > 1:
        ids_str = ", ".join(str(a.get("id")) for a in matches)
        raise SyncError(
            f"Multiple Immich albums share the exact name {album_cfg.name!r} "
            f"(IDs: {ids_str}). Set album_id in config.yaml to disambiguate."
        )
    return matches[0] if matches else None


def _date_bounds(assets: Sequence[dict[str, Any]]) -> tuple[str | None, str | None]:
    dated: list[tuple[datetime, str]] = []
    for asset in assets:
        dt = parse_asset_datetime(asset)
        if dt is not None:
            dated.append((dt, format_immich_utc(dt)))
    if not dated:
        return None, None
    dated.sort(key=lambda item: item[0])
    return dated[0][1], dated[-1][1]


def sync_album(
    album_cfg: AlbumConfig,
    client: ImmichClient,
    ledger: Ledger,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    all_people: list[dict[str, Any]] | None = None,
    all_albums: list[dict[str, Any]] | None = None,
    batch_size: int = 500,
    progress_cb: ProgressCallback | None = None,
) -> AlbumSyncResult:
    """Synchronize a single smart album according to its configuration."""
    started_at = utc_now_iso()
    run_now = now or datetime.now(timezone.utc)
    result = AlbumSyncResult(
        album_key=album_cfg.key,
        album_name=album_cfg.name,
        dry_run=dry_run,
        curation_enabled=album_cfg.curation.curation_enabled,
    )

    try:
        if progress_cb is not None:
            progress_cb("searching", 0, 0, 0, f"Resolving people and searching Immich for {album_cfg.name}...")

        resolved_people = resolve_people(client, album_cfg.people, all_people=all_people)
        person_ids = [p.id for p in resolved_people]

        albums_list = client.list_albums() if all_albums is None else all_albums
        target_album = _find_target_album(client, album_cfg, albums_list)

        existing_asset_ids: set[str] = set()
        if target_album is not None:
            result.album_existed = True
            result.album_id = str(target_album["id"])
            existing_asset_ids = client.get_album_asset_ids(
                result.album_id, album_info=target_album
            )
        else:
            if not album_cfg.create_if_missing:
                raise SyncError(
                    f"Album {album_cfg.name!r} does not exist and create_if_missing is false."
                )
            if dry_run:
                result.would_create = True
            else:
                created = client.create_album(album_cfg.name)
                result.album_id = str(created["id"])
                result.created_album = True
                logger.info(
                    "Created missing Immich album %r (id=%s)",
                    album_cfg.name,
                    result.album_id,
                )

        ledger_before = ledger.get_recorded_asset_ids(album_cfg.key)

        # Seed existing album assets into the ledger (live mode only) so photos
        # that were already in the album stay excluded if later removed manually.
        if not dry_run and existing_asset_ids:
            to_seed = existing_asset_ids - ledger_before
            if to_seed:
                result.seeded_existing_count = ledger.record_assets(
                    album_cfg.key,
                    to_seed,
                    album_id=result.album_id,
                    source="existing",
                )

        cutoff: datetime | None = None
        if album_cfg.max_age_years is not None:
            cutoff = subtract_years_utc(run_now, album_cfg.max_age_years)

        matched_by_id, matched_people_by_asset = search_matching_assets_with_people(
            client, album_cfg, person_ids, cutoff
        )
        result.matched_count = len(matched_by_id)

        # Apply optional local curation (metadata filters, quality scoring, burst dedup, daily cap).
        decided_ids = existing_asset_ids | ledger_before
        curation_outcome = curate_assets(
            matched_by_id,
            album_cfg.curation,
            client,
            ledger,
            target_person_ids=set(person_ids),
            matched_people_by_asset=matched_people_by_asset,
            decided_ids=decided_ids,
            progress_cb=progress_cb,
        )
        selected_by_id = curation_outcome.selected_assets
        selected_ids = set(selected_by_id.keys())

        result.filtered_metadata_count = curation_outcome.filtered_metadata_count
        result.filtered_quality_count = curation_outcome.filtered_quality_count
        result.collapsed_similar_count = curation_outcome.collapsed_similar_count
        result.capped_daily_count = curation_outcome.capped_daily_count
        result.selected_count = len(selected_ids)
        result.sample_clusters = list(curation_outcome.sample_clusters)

        already_in_album = selected_ids & existing_asset_ids
        previously_removed = (selected_ids - existing_asset_ids) & ledger_before
        new_ids = selected_ids - existing_asset_ids - ledger_before

        result.skipped_existing_count = len(already_in_album)
        result.skipped_ledger_count = len(previously_removed)
        result.candidate_add_count = len(new_ids)

        # Deterministic ordering (oldest to newest, then ID) for predictable batching.
        def _sort_key(aid: str) -> tuple[datetime, str]:
            dt = parse_asset_datetime(selected_by_id[aid])
            return (dt or datetime.min.replace(tzinfo=timezone.utc), aid)

        ordered_new_ids = sorted(new_ids, key=_sort_key)
        ordered_new_assets = [selected_by_id[aid] for aid in ordered_new_ids]
        result.oldest_addition_at, result.newest_addition_at = _date_bounds(
            ordered_new_assets
        )
        # Keep up to 16 most recent new assets for UI dry-run visual previews.
        sample_slice = list(reversed(ordered_new_assets[-16:]))
        result.sample_new_assets = [
            {
                "id": str(asset["id"]),
                "date": (
                    format_immich_utc(dt)
                    if (dt := parse_asset_datetime(asset)) is not None
                    else None
                ),
                "type": str(asset.get("type") or "IMAGE"),
                "thumbnailUrl": f"/api/immich/assets/{asset['id']}/thumbnail",
                "quality_score": (
                    round(curation_outcome.metrics_by_id[str(asset["id"])].quality_score, 1)
                    if str(asset["id"]) in curation_outcome.metrics_by_id
                    else None
                ),
                "is_favorite": bool(asset.get("isFavorite")),
            }
            for asset in sample_slice
        ]

        if dry_run:
            if progress_cb is not None:
                progress_cb("done", result.selected_count, result.matched_count, len(curation_outcome.metrics_by_id), "Preview ready.")
            _log_dry_run_summary(result)
            return result

        if ordered_new_ids:
            assert result.album_id is not None

            def _on_add_progress(done: int, total: int) -> None:
                if progress_cb is not None:
                    progress_cb(
                        "adding",
                        done,
                        total,
                        len(curation_outcome.metrics_by_id),
                        f"Adding curated photos to album: {done:,} / {total:,}",
                    )

            if progress_cb is not None:
                progress_cb(
                    "adding",
                    0,
                    len(ordered_new_ids),
                    len(curation_outcome.metrics_by_id),
                    f"Adding {len(ordered_new_ids):,} curated photo(s) to {album_cfg.name}...",
                )
            responses = client.add_assets_to_album(
                result.album_id,
                ordered_new_ids,
                batch_size=batch_size,
                progress_cb=_on_add_progress,
            )
            response_by_id = {
                str(item["id"]): item
                for item in responses
                if isinstance(item, dict) and item.get("id")
            }

            succeeded_ids: list[str] = []
            for aid in ordered_new_ids:
                item = response_by_id.get(aid)
                if item is None:
                    result.failed_assets.append((aid, "missing_from_response"))
                elif item.get("success") is True or item.get("error") == "duplicate":
                    succeeded_ids.append(aid)
                else:
                    err = str(item.get("error") or "unknown_error")
                    result.failed_assets.append((aid, err))

            if succeeded_ids:
                ledger.record_assets(
                    album_cfg.key,
                    succeeded_ids,
                    album_id=result.album_id,
                    source="synced",
                )
            result.added_count = len(succeeded_ids)
            result.failed_add_count = len(result.failed_assets)

            if result.failed_assets:
                sample = ", ".join(
                    f"{aid}:{err}" for aid, err in result.failed_assets[:5]
                )
                result.status = "partial_error"
                result.error = (
                    f"Failed to add {len(result.failed_assets)} of "
                    f"{len(ordered_new_ids)} assets ({sample})"
                )
                logger.warning(
                    "Album %r (%s): %s",
                    album_cfg.name,
                    album_cfg.key,
                    result.error,
                )

        finished_at = utc_now_iso()
        ledger.record_sync_run(
            started_at=started_at,
            finished_at=finished_at,
            album_key=album_cfg.key,
            matched_count=result.matched_count,
            added_count=result.added_count,
            skipped_ledger_count=result.skipped_ledger_count,
            skipped_existing_count=result.skipped_existing_count,
            status=result.status,
            error=result.error,
        )
        _log_live_summary(result)
        return result

    except Exception as exc:
        result.status = "error"
        result.error = str(exc)
        logger.error(
            "Album %r (%s) sync failed: %s",
            album_cfg.name,
            album_cfg.key,
            exc,
        )
        if not dry_run:
            try:
                ledger.record_sync_run(
                    started_at=started_at,
                    finished_at=utc_now_iso(),
                    album_key=album_cfg.key,
                    matched_count=result.matched_count,
                    added_count=result.added_count,
                    skipped_ledger_count=result.skipped_ledger_count,
                    skipped_existing_count=result.skipped_existing_count,
                    status="error",
                    error=result.error,
                )
            except Exception:
                logger.exception("Failed to persist error sync_run for %s", album_cfg.key)
        return result


def rebuild_album(
    album_cfg: AlbumConfig,
    client: ImmichClient,
    ledger: Ledger,
    *,
    now: datetime | None = None,
    batch_size: int = 500,
    progress_cb: ProgressCallback | None = None,
) -> RebuildAlbumResult:
    """Safely clear an Immich album's entries (never deleting library photos), reset its ledger, and re-sync."""
    if progress_cb is not None:
        progress_cb(
            "removing",
            0,
            0,
            0,
            f"Looking up existing Immich album for {album_cfg.name}...",
        )

    all_albums = client.list_albums()
    target_album = _find_target_album(client, album_cfg, all_albums)

    removed_count = 0
    album_id: str | None = None
    if target_album is not None:
        album_id = str(target_album["id"])
        existing_ids = sorted(
            client.get_album_asset_ids(album_id, album_info=target_album)
        )
        total_existing = len(existing_ids)
        if existing_ids:
            if progress_cb is not None:
                progress_cb(
                    "removing",
                    0,
                    total_existing,
                    0,
                    f"Removing {total_existing:,} existing entries from album (library untouched)...",
                )

            def _on_remove(done: int, total: int) -> None:
                if progress_cb is not None:
                    progress_cb(
                        "removing",
                        done,
                        total,
                        0,
                        f"Removing old album entries: {done:,} / {total:,}",
                    )

            responses = client.remove_assets_from_album(
                album_id,
                existing_ids,
                batch_size=batch_size,
                progress_cb=_on_remove,
            )
            failed_removals: list[str] = []
            for item in responses:
                if not isinstance(item, dict):
                    continue
                if item.get("success") is True or item.get("error") == "not_found":
                    removed_count += 1
                else:
                    failed_removals.append(
                        f"{item.get('id')}:{item.get('error') or 'unknown'}"
                    )
            if failed_removals:
                sample = ", ".join(failed_removals[:5])
                raise SyncError(
                    f"Failed to remove {len(failed_removals)} asset(s) from album "
                    f"{album_cfg.name!r} ({sample}); aborting rebuild."
                )

    cleared_ledger = ledger.reset_album_ledger(album_cfg.key)
    logger.info(
        "Rebuild %r (%s): removed %d album entries, cleared %d ledger rows; running fresh sync.",
        album_cfg.name,
        album_cfg.key,
        removed_count,
        cleared_ledger,
    )

    # Refresh album list so sync_album sees the emptied album accurately.
    refreshed_albums = client.list_albums()
    sync_res = sync_album(
        album_cfg,
        client,
        ledger,
        dry_run=False,
        now=now,
        all_albums=refreshed_albums,
        batch_size=batch_size,
        progress_cb=progress_cb,
    )
    if progress_cb is not None and sync_res.ok:
        progress_cb(
            "done",
            sync_res.added_count,
            sync_res.added_count,
            0,
            f"Rebuild complete: added {sync_res.added_count:,} curated photo(s).",
        )
    return RebuildAlbumResult(
        album_key=album_cfg.key,
        album_name=album_cfg.name,
        album_id=album_id or sync_res.album_id,
        removed_from_album_count=removed_count,
        cleared_ledger_count=cleared_ledger,
        sync_result=sync_res,
    )


def sync_all_albums(
    config: AppConfig,
    client: ImmichClient,
    ledger: Ledger,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
    batch_size: int = 500,
) -> list[AlbumSyncResult]:
    """Run one sync pass across all configured albums."""
    run_now = now or datetime.now(timezone.utc)
    all_people = client.list_people(with_hidden=False)
    all_albums = client.list_albums()

    results: list[AlbumSyncResult] = []
    for album_cfg in config.albums:
        res = sync_album(
            album_cfg,
            client,
            ledger,
            dry_run=dry_run,
            now=run_now,
            all_people=all_people,
            all_albums=all_albums,
            batch_size=batch_size,
        )
        results.append(res)
    return results


def _log_dry_run_summary(result: AlbumSyncResult) -> None:
    album_state = "exists" if result.album_existed else "would create"
    date_info = ""
    if result.candidate_add_count > 0 and result.oldest_addition_at and result.newest_addition_at:
        date_info = (
            f" | new photo dates: {result.oldest_addition_at} .. {result.newest_addition_at}"
        )
    logger.info(
        "[DRY-RUN] Album %r (key=%s, status=%s): matched=%d, already_in_album=%d, "
        "previously_removed=%d, would_add=%d%s",
        result.album_name,
        result.album_key,
        album_state,
        result.matched_count,
        result.skipped_existing_count,
        result.skipped_ledger_count,
        result.candidate_add_count,
        date_info,
    )


def _log_live_summary(result: AlbumSyncResult) -> None:
    date_info = ""
    if result.added_count > 0 and result.oldest_addition_at and result.newest_addition_at:
        date_info = (
            f" | added photo dates: {result.oldest_addition_at} .. {result.newest_addition_at}"
        )
    logger.info(
        "Album %r (key=%s, id=%s): matched=%d, already_in_album=%d, "
        "previously_removed=%d, added=%d, failed=%d, seeded_existing=%d%s",
        result.album_name,
        result.album_key,
        result.album_id,
        result.matched_count,
        result.skipped_existing_count,
        result.skipped_ledger_count,
        result.added_count,
        result.failed_add_count,
        result.seeded_existing_count,
        date_info,
    )
