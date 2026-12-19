"""Web server, REST API, thumbnail proxy, and integrated daily scheduler."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from . import __version__
from .config import (
    CURATION_FIELD_NAMES,
    SCREENSAVER_PRESET,
    AlbumConfig,
    ConfigError,
    ImmichConfig,
    load_config,
)
from .curation import ProgressCallback
from .daemon import (
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    compute_next_run,
    heartbeat_path_for_state,
    write_heartbeat,
)
from .immich import ImmichAPIError, ImmichClient
from .ledger import (
    AppSettings,
    Ledger,
    SmartAlbumRecord,
    utc_now_iso,
    validate_album_fields,
)
from .sync import AlbumSyncResult, RebuildAlbumResult, rebuild_album, sync_album

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
PEOPLE_CACHE_TTL_SECONDS = 300.0


def _validate_uuid_param(raw: str) -> str | None:
    """Strictly validate canonical UUID format to prevent SSRF/path traversal."""
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        return None
    try:
        parsed = uuid.UUID(raw)
    except ValueError:
        return None
    if str(parsed) != raw.lower():
        return None
    return str(parsed)


def _parse_bool_query(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class _PeopleCacheEntry:
    fetched_at: float
    people: list[dict[str, Any]]


@dataclass
class JobState:
    """In-memory progress tracker for long-running preview, sync, and rebuild jobs."""

    job_id: str
    kind: str
    album_key: str | None = None
    status: str = "running"
    phase: str = "starting"
    processed: int = 0
    total: int = 0
    cached: int = 0
    message: str = "Starting..."
    started_at: str = field(default_factory=utc_now_iso)
    updated_at: str = field(default_factory=utc_now_iso)
    finished_at: str | None = None
    result: dict[str, Any] | None = None
    error: str | None = None

    def update_progress(
        self,
        phase: str,
        processed: int,
        total: int,
        cached: int,
        message: str,
    ) -> None:
        self.phase = phase
        self.processed = processed
        self.total = total
        self.cached = cached
        self.message = message
        self.updated_at = utc_now_iso()

    def mark_completed(self, result: dict[str, Any], message: str = "Completed.") -> None:
        self.status = "completed"
        self.phase = "done"
        self.result = result
        self.message = message
        now_iso = utc_now_iso()
        self.updated_at = now_iso
        self.finished_at = now_iso

    def mark_failed(self, error: str) -> None:
        self.status = "failed"
        self.phase = "error"
        self.error = error
        self.message = error
        now_iso = utc_now_iso()
        self.updated_at = now_iso
        self.finished_at = now_iso

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "album_key": self.album_key,
            "status": self.status,
            "phase": self.phase,
            "processed": self.processed,
            "total": self.total,
            "cached": self.cached,
            "message": self.message,
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "result": self.result,
            "error": self.error,
        }


def _extract_curation_kwargs(body: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if "curation" in body:
        out["curation"] = body["curation"]
    for field_name in CURATION_FIELD_NAMES:
        if field_name in body:
            out[field_name] = body[field_name]
    return out


@dataclass
class WebRuntime:
    """Shared runtime state for the web app and its integrated daily scheduler."""

    immich_config: ImmichConfig
    api_key: str
    state_path: Path
    client_factory: Callable[[ImmichConfig, str], ImmichClient] | None = None
    enable_scheduler: bool = True
    heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS

    sync_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    sync_in_progress: bool = False
    sync_target: str | None = None

    scheduler_running: bool = False
    next_run_at: datetime | None = None
    last_scheduled_run_at: str | None = None
    last_scheduled_status: str | None = None

    _scheduler_task: asyncio.Task[None] | None = None
    _stop_event: asyncio.Event | None = None
    _wakeup_event: asyncio.Event | None = None
    _people_cache: dict[bool, _PeopleCacheEntry] = field(default_factory=dict)
    _jobs: dict[str, JobState] = field(default_factory=dict)
    _job_tasks: set[asyncio.Task[None]] = field(default_factory=set)

    def create_job(
        self, kind: str, *, album_key: str | None = None, message: str = "Starting..."
    ) -> JobState:
        # Prune old completed jobs to keep memory bounded.
        if len(self._jobs) >= 60:
            finished = [
                jid
                for jid, j in self._jobs.items()
                if j.status in ("completed", "failed")
            ]
            for jid in finished[: max(1, len(finished) - 25)]:
                self._jobs.pop(jid, None)

        job = JobState(
            job_id=str(uuid.uuid4()),
            kind=kind,
            album_key=album_key,
            message=message,
        )
        self._jobs[job.job_id] = job
        return job

    def get_job(self, job_id: str) -> JobState | None:
        return self._jobs.get(job_id)

    def active_jobs(self) -> list[dict[str, Any]]:
        return [
            j.to_dict()
            for j in self._jobs.values()
            if j.status in ("queued", "running")
        ]

    def track_job_task(self, task: asyncio.Task[None]) -> None:
        self._job_tasks.add(task)
        task.add_done_callback(self._job_tasks.discard)

    def make_client(self) -> ImmichClient:
        if self.client_factory is not None:
            return self.client_factory(self.immich_config, self.api_key)
        return ImmichClient(
            self.immich_config.url,
            self.api_key,
            timeout=self.immich_config.timeout,
            verify_ssl=self.immich_config.verify_ssl,
        )

    def open_ledger(self, *, read_only: bool = False) -> Ledger:
        return Ledger(self.state_path, read_only=read_only)

    def wake_scheduler(self) -> None:
        if self._wakeup_event is not None:
            self._wakeup_event.set()

    def _enrich_album(
        self,
        record: SmartAlbumRecord,
        tracked_counts: dict[str, int],
        latest_runs: dict[str, dict[str, object]],
    ) -> dict[str, Any]:
        data = record.to_dict()
        data["tracked_count"] = tracked_counts.get(record.key, 0)
        data["last_run"] = latest_runs.get(record.key)
        return data

    def list_enriched_albums_sync(self) -> list[dict[str, Any]]:
        with self.open_ledger() as ledger:
            albums = ledger.list_smart_albums()
            tracked = ledger.get_tracked_counts()
            latest = ledger.get_latest_sync_runs()
        return [self._enrich_album(rec, tracked, latest) for rec in albums]

    def get_enriched_album_sync(self, key: str) -> dict[str, Any] | None:
        with self.open_ledger() as ledger:
            rec = ledger.get_smart_album(key)
            if rec is None:
                return None
            tracked = ledger.get_tracked_counts()
            latest = ledger.get_latest_sync_runs()
        return self._enrich_album(rec, tracked, latest)

    def get_people_sync(
        self,
        *,
        include_hidden: bool = False,
        include_unnamed: bool = False,
        refresh: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        now = time.monotonic()
        entry = self._people_cache.get(include_hidden)
        cached = False
        if (
            not refresh
            and entry is not None
            and (now - entry.fetched_at) < PEOPLE_CACHE_TTL_SECONDS
        ):
            raw_people = entry.people
            cached = True
        else:
            with self.make_client() as client:
                raw_people = client.list_people(with_hidden=include_hidden)
            self._people_cache[include_hidden] = _PeopleCacheEntry(
                fetched_at=now, people=raw_people
            )

        out: list[dict[str, Any]] = []
        for person in raw_people:
            pid = str(person.get("id") or "").strip()
            if not pid:
                continue
            is_hidden = bool(person.get("isHidden", False))
            if not include_hidden and is_hidden:
                continue
            name = str(person.get("name") or "").strip()
            if not include_unnamed and not name:
                continue
            out.append(
                {
                    "id": pid,
                    "name": name or "(Unnamed)",
                    "isHidden": is_hidden,
                    "isFavorite": bool(person.get("isFavorite", False)),
                    "thumbnailUrl": f"/api/immich/people/{pid}/thumbnail",
                }
            )
        out.sort(key=lambda p: (p["name"].casefold(), p["id"]))
        return out, cached

    def run_single_album_sync(
        self,
        album_cfg: AlbumConfig,
        *,
        dry_run: bool,
        progress_cb: ProgressCallback | None = None,
    ) -> AlbumSyncResult:
        # When curation needs visual analysis during dry-run preview, open a writable
        # SQLite handle solely to cache `asset_metrics` so repeated previews are instant.
        # `dry_run=True` still guarantees zero writes to `added_assets`, `sync_runs`, or Immich.
        ledger_ro = dry_run and not album_cfg.curation.needs_visual_analysis
        with self.make_client() as client, self.open_ledger(read_only=ledger_ro) as ledger:
            return sync_album(
                album_cfg,
                client,
                ledger,
                dry_run=dry_run,
                progress_cb=progress_cb,
            )

    def run_single_album_rebuild(
        self,
        album_cfg: AlbumConfig,
        *,
        progress_cb: ProgressCallback | None = None,
    ) -> RebuildAlbumResult:
        with self.make_client() as client, self.open_ledger(read_only=False) as ledger:
            return rebuild_album(
                album_cfg,
                client,
                ledger,
                progress_cb=progress_cb,
            )

    def run_enabled_albums_sync(
        self, *, progress_cb: ProgressCallback | None = None
    ) -> list[AlbumSyncResult]:
        with self.open_ledger() as ledger:
            albums = [a for a in ledger.list_smart_albums() if a.enabled]

        if not albums:
            return []

        results: list[AlbumSyncResult] = []
        total_albums = len(albums)
        with self.make_client() as client, self.open_ledger() as ledger:
            all_people = client.list_people(with_hidden=False)
            all_albums = client.list_albums()
            for idx, rec in enumerate(albums, start=1):
                def _scoped_cb(
                    phase: str,
                    processed: int,
                    total: int,
                    cached: int,
                    message: str,
                    *,
                    _idx: int = idx,
                    _name: str = rec.name,
                ) -> None:
                    if progress_cb is not None:
                        progress_cb(
                            phase,
                            processed,
                            total,
                            cached,
                            f"[{_idx}/{total_albums} {_name}] {message}",
                        )

                res = sync_album(
                    rec.to_album_config(),
                    client,
                    ledger,
                    dry_run=False,
                    all_people=all_people,
                    all_albums=all_albums,
                    progress_cb=_scoped_cb if progress_cb is not None else None,
                )
                results.append(res)
        return results

    async def execute_sync_all(
        self,
        *,
        scheduled: bool = False,
        progress_cb: ProgressCallback | None = None,
    ) -> list[AlbumSyncResult]:
        async with self.sync_lock:
            self.sync_in_progress = True
            self.sync_target = "all"
            try:
                results = await asyncio.to_thread(
                    self.run_enabled_albums_sync, progress_cb=progress_cb
                )
                if scheduled:
                    self.last_scheduled_run_at = datetime.now(timezone.utc).isoformat()
                    self.last_scheduled_status = (
                        "ok" if all(r.ok for r in results) else "error"
                    )
                return results
            except Exception:
                if scheduled:
                    self.last_scheduled_run_at = datetime.now(timezone.utc).isoformat()
                    self.last_scheduled_status = "error"
                raise
            finally:
                self.sync_in_progress = False
                self.sync_target = None

    async def _scheduler_loop(self) -> None:
        assert self._stop_event is not None
        assert self._wakeup_event is not None
        hb_path = heartbeat_path_for_state(self.state_path)
        self.scheduler_running = True

        try:
            with self.open_ledger() as ledger:
                settings = ledger.get_app_settings()
            write_heartbeat(hb_path, last_sync_status="starting")

            if settings.run_on_startup and not self._stop_event.is_set():
                logger.info("run_on_startup=true; running initial scheduled sync pass.")
                try:
                    await self.execute_sync_all(scheduled=True)
                except Exception:
                    logger.exception("Initial startup sync pass failed.")

            while not self._stop_event.is_set():
                self._wakeup_event.clear()
                with self.open_ledger() as ledger:
                    settings = ledger.get_app_settings()

                if not settings.schedule_enabled:
                    self.next_run_at = None
                    write_heartbeat(
                        hb_path,
                        last_sync_status=self.last_scheduled_status or "idle",
                        next_run_at=None,
                    )
                    await self._wait_or_stop(self.heartbeat_interval_seconds)
                    continue

                next_run = compute_next_run(
                    datetime.now(), settings.to_schedule_config()
                )
                self.next_run_at = next_run
                write_heartbeat(
                    hb_path,
                    last_sync_status=self.last_scheduled_status or "idle",
                    next_run_at=next_run,
                )

                while not self._stop_event.is_set() and not self._wakeup_event.is_set():
                    remaining = (next_run - datetime.now().astimezone()).total_seconds()
                    if remaining <= 0:
                        break
                    chunk = min(remaining, self.heartbeat_interval_seconds)
                    await self._wait_or_stop(chunk)
                    write_heartbeat(
                        hb_path,
                        last_sync_status=self.last_scheduled_status or "idle",
                        next_run_at=next_run,
                    )

                if self._stop_event.is_set() or self._wakeup_event.is_set():
                    continue

                logger.info("Starting scheduled daily sync pass.")
                write_heartbeat(hb_path, last_sync_status="running")
                try:
                    await self.execute_sync_all(scheduled=True)
                except Exception:
                    logger.exception("Scheduled sync pass failed.")
                write_heartbeat(
                    hb_path, last_sync_status=self.last_scheduled_status or "error"
                )
        finally:
            self.scheduler_running = False
            self.next_run_at = None

    async def _wait_or_stop(self, timeout: float) -> None:
        assert self._stop_event is not None
        assert self._wakeup_event is not None
        stop_task = asyncio.create_task(self._stop_event.wait())
        wake_task = asyncio.create_task(self._wakeup_event.wait())
        try:
            await asyncio.wait(
                {stop_task, wake_task},
                timeout=max(0.05, timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            stop_task.cancel()
            wake_task.cancel()

    async def start(self) -> None:
        # Ensure DB schema exists on startup.
        with self.open_ledger() as ledger:
            ledger.verify_read_write()
        if self.enable_scheduler:
            self._stop_event = asyncio.Event()
            self._wakeup_event = asyncio.Event()
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._scheduler_task is not None:
            try:
                await asyncio.wait_for(self._scheduler_task, timeout=5.0)
            except asyncio.TimeoutError:
                self._scheduler_task.cancel()
            self._scheduler_task = None
        for task in list(self._job_tasks):
            task.cancel()
        if self._job_tasks:
            await asyncio.gather(*list(self._job_tasks), return_exceptions=True)
            self._job_tasks.clear()


async def _read_json_body(request: Request) -> dict[str, Any]:
    try:
        payload = await request.json()
    except Exception as exc:
        raise ValueError("Request body must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Request body must be a JSON object.")
    return payload


def import_yaml_if_needed(
    state_path: Path, config_path: str | Path | None
) -> int:
    """Import albums/schedule from YAML into SQLite if smart_albums is empty."""
    if not config_path:
        return 0
    cfg_file = Path(config_path)
    if not cfg_file.is_file():
        return 0
    try:
        app_cfg = load_config(cfg_file)
    except ConfigError as exc:
        logger.warning("Skipping YAML import from %s: %s", cfg_file, exc)
        return 0
    with Ledger(state_path) as ledger:
        count = ledger.import_albums_if_empty(app_cfg.albums, app_cfg.schedule)
    if count > 0:
        logger.info(
            "Imported %d smart album(s) from %s into SQLite (%s).",
            count,
            cfg_file,
            state_path,
        )
    return count


def create_app(
    *,
    immich_config: ImmichConfig,
    api_key: str,
    state_path: str | Path,
    client_factory: Callable[[ImmichConfig, str], ImmichClient] | None = None,
    enable_scheduler: bool = True,
    heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
) -> Starlette:
    """Create the Starlette ASGI application serving the UI and REST API."""
    runtime = WebRuntime(
        immich_config=immich_config,
        api_key=api_key,
        state_path=Path(state_path),
        client_factory=client_factory,
        enable_scheduler=enable_scheduler,
        heartbeat_interval_seconds=heartbeat_interval_seconds,
    )

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        await runtime.start()
        try:
            yield
        finally:
            await runtime.stop()

    async def index(_request: Request) -> Response:
        return FileResponse(STATIC_DIR / "index.html")

    async def healthz(_request: Request) -> JSONResponse:
        try:
            def _check_db() -> AppSettings:
                with runtime.open_ledger() as ledger:
                    ledger.verify_read_write()
                    return ledger.get_app_settings()

            settings = await asyncio.to_thread(_check_db)
        except Exception as exc:
            logger.error("Healthcheck DB check failed: %s", exc)
            return JSONResponse(
                {"status": "error", "db": "error", "error": str(exc)},
                status_code=503,
            )

        return JSONResponse(
            {
                "status": "ok",
                "db": "ok",
                "scheduler": {
                    "running": runtime.scheduler_running,
                    "enabled": settings.schedule_enabled,
                    "schedule_time": settings.schedule_time,
                    "next_run_at": (
                        runtime.next_run_at.isoformat()
                        if runtime.next_run_at
                        else None
                    ),
                    "sync_in_progress": runtime.sync_in_progress,
                },
            }
        )

    async def get_status(_request: Request) -> JSONResponse:
        def _fetch_status() -> tuple[dict[str, Any], AppSettings, int]:
            with runtime.open_ledger() as ledger:
                settings = ledger.get_app_settings()
                metrics_count = ledger.get_asset_metrics_count()

            immich_status: dict[str, Any] = {
                "url": runtime.immich_config.url,
                "connected": False,
                "version": None,
                "error": None,
            }
            try:
                with runtime.make_client() as client:
                    ver = client.get_server_version()
                version_str = f"v{ver.get('major', '?')}.{ver.get('minor', '?')}.{ver.get('patch', '?')}"
                immich_status["connected"] = True
                immich_status["version"] = version_str
            except Exception as exc:
                immich_status["error"] = str(exc)

            return immich_status, settings, metrics_count

        immich_status, settings, metrics_count = await asyncio.to_thread(_fetch_status)
        next_run = runtime.next_run_at
        if next_run is None and settings.schedule_enabled:
            next_run = compute_next_run(datetime.now(), settings.to_schedule_config())

        tz_name = os.environ.get("TZ") or datetime.now().astimezone().tzname() or "UTC"
        return JSONResponse(
            {
                "app_version": __version__,
                "timezone": tz_name,
                "immich": immich_status,
                "settings": settings.to_dict(),
                "scheduler": {
                    "running": runtime.scheduler_running,
                    "enabled": settings.schedule_enabled,
                    "next_run_at": next_run.isoformat() if next_run else None,
                    "last_scheduled_run_at": runtime.last_scheduled_run_at,
                    "last_scheduled_status": runtime.last_scheduled_status,
                },
                "sync_in_progress": runtime.sync_in_progress,
                "sync_target": runtime.sync_target,
                "active_jobs": runtime.active_jobs(),
                "metrics_cached_count": metrics_count,
                "screensaver_preset": SCREENSAVER_PRESET,
            }
        )

    async def put_settings(request: Request) -> JSONResponse:
        try:
            body = await _read_json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        def _update() -> AppSettings:
            with runtime.open_ledger() as ledger:
                return ledger.update_app_settings(
                    schedule_enabled=body.get("schedule_enabled"),
                    schedule_time=body.get("schedule_time"),
                    run_on_startup=body.get("run_on_startup"),
                )

        try:
            settings = await asyncio.to_thread(_update)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        runtime.wake_scheduler()
        next_run = (
            compute_next_run(datetime.now(), settings.to_schedule_config()).isoformat()
            if settings.schedule_enabled
            else None
        )
        return JSONResponse({"settings": settings.to_dict(), "next_run_at": next_run})

    async def get_immich_people(request: Request) -> JSONResponse:
        refresh = _parse_bool_query(request.query_params.get("refresh"), False)
        include_hidden = _parse_bool_query(
            request.query_params.get("include_hidden"), False
        )
        include_unnamed = _parse_bool_query(
            request.query_params.get("include_unnamed"), False
        )
        try:
            people, cached = await asyncio.to_thread(
                runtime.get_people_sync,
                include_hidden=include_hidden,
                include_unnamed=include_unnamed,
                refresh=refresh,
            )
        except ImmichAPIError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

        return JSONResponse(
            {"people": people, "cached": cached, "total": len(people)}
        )

    async def get_person_thumbnail(request: Request) -> Response:
        raw_id = request.path_params.get("person_id", "")
        clean_id = _validate_uuid_param(raw_id)
        if clean_id is None:
            return JSONResponse(
                {"error": "Invalid person_id; expected canonical UUID."},
                status_code=400,
            )

        def _fetch() -> tuple[bytes, str] | None:
            with runtime.make_client() as client:
                return client.get_person_thumbnail(clean_id)

        try:
            res = await asyncio.to_thread(_fetch)
        except ImmichAPIError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

        if res is None:
            return JSONResponse({"error": "Person thumbnail not found."}, status_code=404)

        content, content_type = res
        return Response(
            content=content,
            media_type=content_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def get_immich_albums(_request: Request) -> JSONResponse:
        def _fetch() -> list[dict[str, Any]]:
            with runtime.make_client() as client:
                albums = client.list_albums()
            cleaned = [
                {
                    "id": str(a["id"]),
                    "albumName": str(a.get("albumName") or ""),
                    "assetCount": int(a.get("assetCount") or 0),
                }
                for a in albums
                if a.get("id")
            ]
            cleaned.sort(key=lambda a: (a["albumName"].casefold(), a["id"]))
            return cleaned

        try:
            albums = await asyncio.to_thread(_fetch)
        except ImmichAPIError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

        return JSONResponse({"albums": albums})

    async def get_asset_thumbnail(request: Request) -> Response:
        raw_id = request.path_params.get("asset_id", "")
        clean_id = _validate_uuid_param(raw_id)
        if clean_id is None:
            return JSONResponse(
                {"error": "Invalid asset_id; expected canonical UUID."},
                status_code=400,
            )

        size = request.query_params.get("size", "thumbnail").strip().lower()
        if size not in ("thumbnail", "preview"):
            return JSONResponse(
                {"error": "size must be 'thumbnail' or 'preview'."}, status_code=400
            )

        def _fetch() -> tuple[bytes, str] | None:
            with runtime.make_client() as client:
                return client.get_asset_thumbnail(clean_id, size=size)

        try:
            res = await asyncio.to_thread(_fetch)
        except ImmichAPIError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

        if res is None:
            return JSONResponse({"error": "Asset thumbnail not found."}, status_code=404)

        content, content_type = res
        return Response(
            content=content,
            media_type=content_type,
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def list_albums(_request: Request) -> JSONResponse:
        albums = await asyncio.to_thread(runtime.list_enriched_albums_sync)
        return JSONResponse({"albums": albums})

    async def create_album(request: Request) -> JSONResponse:
        try:
            body = await _read_json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        def _create() -> dict[str, Any]:
            curation_kwargs = _extract_curation_kwargs(body)
            with runtime.open_ledger() as ledger:
                rec = ledger.create_smart_album(
                    key=body.get("key"),
                    name=body.get("name"),
                    album_id=body.get("album_id"),
                    enabled=body.get("enabled", True),
                    create_if_missing=body.get("create_if_missing", True),
                    people=body.get("people") or [],
                    match_mode=body.get("match_mode", body.get("match", "any")),
                    media_type=body.get("media_type", "image"),
                    include_archived=body.get("include_archived", False),
                    include_hidden=body.get("include_hidden", False),
                    max_age_years=(
                        body["max_age_years"] if "max_age_years" in body else 10.0
                    ),
                    **curation_kwargs,
                )
                tracked = ledger.get_tracked_counts()
                latest = ledger.get_latest_sync_runs()
                return runtime._enrich_album(rec, tracked, latest)

        try:
            album = await asyncio.to_thread(_create)
        except ValueError as exc:
            status = 409 if "already exists" in str(exc).lower() else 400
            return JSONResponse({"error": str(exc)}, status_code=status)

        return JSONResponse({"album": album}, status_code=201)

    async def update_album(request: Request) -> JSONResponse:
        key = request.path_params["key"]
        try:
            body = await _read_json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        def _update() -> dict[str, Any]:
            with runtime.open_ledger() as ledger:
                kwargs: dict[str, Any] = _extract_curation_kwargs(body)
                if "name" in body:
                    kwargs["name"] = body["name"]
                if "people" in body:
                    kwargs["people"] = body["people"]
                if "album_id" in body:
                    kwargs["album_id"] = body["album_id"]
                if "enabled" in body:
                    kwargs["enabled"] = body["enabled"]
                if "create_if_missing" in body:
                    kwargs["create_if_missing"] = body["create_if_missing"]
                if "match_mode" in body or "match" in body:
                    kwargs["match_mode"] = body.get("match_mode", body.get("match"))
                if "media_type" in body:
                    kwargs["media_type"] = body["media_type"]
                if "include_archived" in body:
                    kwargs["include_archived"] = body["include_archived"]
                if "include_hidden" in body:
                    kwargs["include_hidden"] = body["include_hidden"]
                if "max_age_years" in body:
                    kwargs["max_age_years"] = body["max_age_years"]

                rec = ledger.update_smart_album(key, **kwargs)
                tracked = ledger.get_tracked_counts()
                latest = ledger.get_latest_sync_runs()
                return runtime._enrich_album(rec, tracked, latest)

        try:
            album = await asyncio.to_thread(_update)
        except KeyError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        return JSONResponse({"album": album})

    async def delete_album(request: Request) -> JSONResponse:
        key = request.path_params["key"]
        clear_ledger = _parse_bool_query(
            request.query_params.get("clear_ledger"), False
        )

        def _delete() -> bool:
            with runtime.open_ledger() as ledger:
                return ledger.delete_smart_album(key, clear_ledger=clear_ledger)

        deleted = await asyncio.to_thread(_delete)
        if not deleted:
            return JSONResponse(
                {"error": f"Smart album {key!r} not found."}, status_code=404
            )
        return JSONResponse(
            {"deleted": True, "key": key, "ledger_cleared": clear_ledger}
        )

    async def get_job(request: Request) -> JSONResponse:
        job_id = request.path_params["job_id"]
        job = runtime.get_job(job_id)
        if job is None:
            return JSONResponse({"error": f"Job {job_id!r} not found."}, status_code=404)
        return JSONResponse({"job": job.to_dict()})

    async def preview_album(request: Request) -> JSONResponse:
        run_async = _parse_bool_query(request.query_params.get("async"), False)
        try:
            body = await _read_json_body(request)
            curation_kwargs = _extract_curation_kwargs(body)
            validated = validate_album_fields(
                name=body.get("name"),
                people=body.get("people") or [],
                album_id=body.get("album_id"),
                enabled=body.get("enabled", True),
                create_if_missing=body.get("create_if_missing", True),
                match_mode=body.get("match_mode", body.get("match", "any")),
                media_type=body.get("media_type", "image"),
                include_archived=body.get("include_archived", False),
                include_hidden=body.get("include_hidden", False),
                max_age_years=(
                    body["max_age_years"] if "max_age_years" in body else 10.0
                ),
                **curation_kwargs,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        preview_key = str(body.get("key") or "__preview__").strip() or "__preview__"
        album_cfg = AlbumConfig(
            key=preview_key,
            name=validated["name"],
            people=validated["people"],
            album_id=validated["album_id"],
            create_if_missing=validated["create_if_missing"],
            match=validated["match_mode"],
            media_type=validated["media_type"],
            include_archived=validated["include_archived"],
            include_hidden=validated["include_hidden"],
            max_age_years=validated["max_age_years"],
            curation=validated["curation"],
        )

        if run_async:
            job = runtime.create_job(
                "preview",
                album_key=preview_key,
                message=f"Starting preview for {album_cfg.name}...",
            )

            async def _runner() -> None:
                try:
                    res = await asyncio.to_thread(
                        runtime.run_single_album_sync,
                        album_cfg,
                        dry_run=True,
                        progress_cb=job.update_progress,
                    )
                    if res.ok:
                        job.mark_completed(
                            {"preview": res.to_dict()},
                            message="Preview complete.",
                        )
                    else:
                        job.mark_failed(res.error or "Preview failed.")
                except Exception as exc:
                    job.mark_failed(str(exc))

            runtime.track_job_task(asyncio.create_task(_runner()))
            return JSONResponse(
                {"job_id": job.job_id, "job": job.to_dict()}, status_code=202
            )

        result = await asyncio.to_thread(
            runtime.run_single_album_sync, album_cfg, dry_run=True
        )
        status = 200 if result.ok else 400
        return JSONResponse({"preview": result.to_dict()}, status_code=status)

    async def dry_run_album(request: Request) -> JSONResponse:
        key = request.path_params["key"]
        run_async = _parse_bool_query(request.query_params.get("async"), False)

        def _load() -> SmartAlbumRecord | None:
            with runtime.open_ledger(read_only=True) as ledger:
                return ledger.get_smart_album(key)

        rec = await asyncio.to_thread(_load)
        if rec is None:
            return JSONResponse(
                {"error": f"Smart album {key!r} not found."}, status_code=404
            )

        if run_async:
            job = runtime.create_job(
                "dry_run",
                album_key=key,
                message=f"Starting dry-run preview for {rec.name}...",
            )

            async def _runner() -> None:
                try:
                    res = await asyncio.to_thread(
                        runtime.run_single_album_sync,
                        rec.to_album_config(),
                        dry_run=True,
                        progress_cb=job.update_progress,
                    )
                    if res.ok:
                        job.mark_completed(
                            {"result": res.to_dict()},
                            message="Dry-run preview complete.",
                        )
                    else:
                        job.mark_failed(res.error or "Dry-run preview failed.")
                except Exception as exc:
                    job.mark_failed(str(exc))

            runtime.track_job_task(asyncio.create_task(_runner()))
            return JSONResponse(
                {"job_id": job.job_id, "job": job.to_dict()}, status_code=202
            )

        result = await asyncio.to_thread(
            runtime.run_single_album_sync, rec.to_album_config(), dry_run=True
        )
        return JSONResponse({"result": result.to_dict()})

    async def sync_one_album(request: Request) -> JSONResponse:
        key = request.path_params["key"]
        run_async = _parse_bool_query(request.query_params.get("async"), False)

        def _load() -> SmartAlbumRecord | None:
            with runtime.open_ledger() as ledger:
                return ledger.get_smart_album(key)

        rec = await asyncio.to_thread(_load)
        if rec is None:
            return JSONResponse(
                {"error": f"Smart album {key!r} not found."}, status_code=404
            )

        if runtime.sync_in_progress or runtime.sync_lock.locked():
            return JSONResponse(
                {"error": "Another sync is already in progress. Please wait."},
                status_code=409,
            )

        if run_async:
            runtime.sync_in_progress = True
            runtime.sync_target = key
            job = runtime.create_job(
                "sync",
                album_key=key,
                message=f"Starting sync for {rec.name}...",
            )

            async def _runner() -> None:
                try:
                    async with runtime.sync_lock:
                        result = await asyncio.to_thread(
                            runtime.run_single_album_sync,
                            rec.to_album_config(),
                            dry_run=False,
                            progress_cb=job.update_progress,
                        )
                    album = await asyncio.to_thread(
                        runtime.get_enriched_album_sync, key
                    )
                    job.mark_completed(
                        {"result": result.to_dict(), "album": album},
                        message=(
                            f"Sync complete: added {result.added_count:,} photo(s)."
                            if result.ok
                            else (result.error or "Sync completed with errors.")
                        ),
                    )
                except Exception as exc:
                    job.mark_failed(str(exc))
                finally:
                    runtime.sync_in_progress = False
                    runtime.sync_target = None

            runtime.track_job_task(asyncio.create_task(_runner()))
            return JSONResponse(
                {"job_id": job.job_id, "job": job.to_dict()}, status_code=202
            )

        async with runtime.sync_lock:
            runtime.sync_in_progress = True
            runtime.sync_target = key
            try:
                result = await asyncio.to_thread(
                    runtime.run_single_album_sync, rec.to_album_config(), dry_run=False
                )
            finally:
                runtime.sync_in_progress = False
                runtime.sync_target = None

        album = await asyncio.to_thread(runtime.get_enriched_album_sync, key)
        return JSONResponse({"result": result.to_dict(), "album": album})

    async def rebuild_one_album(request: Request) -> JSONResponse:
        key = request.path_params["key"]
        try:
            body = await _read_json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        if body.get("confirm") is not True:
            return JSONResponse(
                {
                    "error": 'Rebuilding an album requires explicit confirmation: {"confirm": true}.'
                },
                status_code=400,
            )

        def _load() -> SmartAlbumRecord | None:
            with runtime.open_ledger() as ledger:
                return ledger.get_smart_album(key)

        rec = await asyncio.to_thread(_load)
        if rec is None:
            return JSONResponse(
                {"error": f"Smart album {key!r} not found."}, status_code=404
            )

        if runtime.sync_in_progress or runtime.sync_lock.locked():
            return JSONResponse(
                {"error": "Another sync or rebuild is already in progress. Please wait."},
                status_code=409,
            )

        runtime.sync_in_progress = True
        runtime.sync_target = key
        job = runtime.create_job(
            "rebuild",
            album_key=key,
            message=f"Starting rebuild for {rec.name}...",
        )

        async def _runner() -> None:
            try:
                async with runtime.sync_lock:
                    rebuild_res = await asyncio.to_thread(
                        runtime.run_single_album_rebuild,
                        rec.to_album_config(),
                        progress_cb=job.update_progress,
                    )
                album = await asyncio.to_thread(runtime.get_enriched_album_sync, key)
                payload = rebuild_res.to_dict()
                payload["album"] = album
                if rebuild_res.ok:
                    job.mark_completed(
                        payload,
                        message=(
                            f"Rebuild complete: removed {rebuild_res.removed_from_album_count:,} "
                            f"old entries and added {rebuild_res.sync_result.added_count:,} curated photo(s)."
                        ),
                    )
                else:
                    job.mark_failed(
                        rebuild_res.sync_result.error or "Rebuild completed with errors."
                    )
            except Exception as exc:
                job.mark_failed(str(exc))
            finally:
                runtime.sync_in_progress = False
                runtime.sync_target = None

        runtime.track_job_task(asyncio.create_task(_runner()))
        return JSONResponse(
            {"job_id": job.job_id, "job": job.to_dict()}, status_code=202
        )

    async def sync_all(request: Request) -> JSONResponse:
        run_async = _parse_bool_query(request.query_params.get("async"), False)
        if runtime.sync_in_progress or runtime.sync_lock.locked():
            return JSONResponse(
                {"error": "A sync is already in progress. Please wait."},
                status_code=409,
            )

        if run_async:
            runtime.sync_in_progress = True
            runtime.sync_target = "all"
            job = runtime.create_job(
                "sync_all",
                album_key=None,
                message="Starting sync across all enabled albums...",
            )

            async def _runner() -> None:
                try:
                    results = await runtime.execute_sync_all(
                        scheduled=False, progress_cb=job.update_progress
                    )
                    succeeded = sum(1 for r in results if r.ok)
                    failed = len(results) - succeeded
                    job.mark_completed(
                        {
                            "results": [r.to_dict() for r in results],
                            "total_albums": len(results),
                            "succeeded": succeeded,
                            "failed": failed,
                        },
                        message=f"Sync complete: {succeeded}/{len(results)} album(s) succeeded.",
                    )
                except Exception as exc:
                    job.mark_failed(str(exc))
                finally:
                    runtime.sync_in_progress = False
                    runtime.sync_target = None

            runtime.track_job_task(asyncio.create_task(_runner()))
            return JSONResponse(
                {"job_id": job.job_id, "job": job.to_dict()}, status_code=202
            )

        try:
            results = await runtime.execute_sync_all(scheduled=False)
        except ImmichAPIError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

        succeeded = sum(1 for r in results if r.ok)
        failed = len(results) - succeeded
        return JSONResponse(
            {
                "results": [r.to_dict() for r in results],
                "total_albums": len(results),
                "succeeded": succeeded,
                "failed": failed,
            }
        )

    async def get_runs(request: Request) -> JSONResponse:
        album_key = request.query_params.get("album_key") or None
        raw_limit = request.query_params.get("limit", "50")
        try:
            limit = max(1, min(500, int(raw_limit)))
        except ValueError:
            return JSONResponse({"error": "limit must be an integer."}, status_code=400)

        def _fetch() -> list[dict[str, object]]:
            with runtime.open_ledger() as ledger:
                return ledger.list_sync_runs(
                    album_key=album_key, limit=limit, newest_first=True
                )

        runs = await asyncio.to_thread(_fetch)
        return JSONResponse({"runs": runs})

    async def reset_ledger(request: Request) -> JSONResponse:
        key = request.path_params["key"]
        try:
            body = await _read_json_body(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        if body.get("confirm") is not True:
            return JSONResponse(
                {
                    "error": 'Resetting an album ledger requires explicit confirmation: {"confirm": true}.'
                },
                status_code=400,
            )

        def _reset() -> int | None:
            with runtime.open_ledger() as ledger:
                if ledger.get_smart_album(key) is None:
                    return None
                return ledger.reset_album_ledger(key)

        removed = await asyncio.to_thread(_reset)
        if removed is None:
            return JSONResponse(
                {"error": f"Smart album {key!r} not found."}, status_code=404
            )
        return JSONResponse({"key": key, "removed_count": removed})

    routes = [
        Route("/", index, methods=["GET"]),
        Route("/healthz", healthz, methods=["GET"]),
        Route("/api/status", get_status, methods=["GET"]),
        Route("/api/settings", put_settings, methods=["PUT"]),
        Route("/api/jobs/{job_id}", get_job, methods=["GET"]),
        Route("/api/immich/people", get_immich_people, methods=["GET"]),
        Route(
            "/api/immich/people/{person_id:path}/thumbnail",
            get_person_thumbnail,
            methods=["GET"],
        ),
        Route("/api/immich/albums", get_immich_albums, methods=["GET"]),
        Route(
            "/api/immich/assets/{asset_id:path}/thumbnail",
            get_asset_thumbnail,
            methods=["GET"],
        ),
        Route("/api/albums", list_albums, methods=["GET"]),
        Route("/api/albums", create_album, methods=["POST"]),
        Route("/api/albums/preview", preview_album, methods=["POST"]),
        Route("/api/albums/{key}/dry-run", dry_run_album, methods=["POST"]),
        Route("/api/albums/{key}/sync", sync_one_album, methods=["POST"]),
        Route("/api/albums/{key}/rebuild", rebuild_one_album, methods=["POST"]),
        Route("/api/albums/{key}/reset-ledger", reset_ledger, methods=["POST"]),
        Route("/api/albums/{key}", update_album, methods=["PUT"]),
        Route("/api/albums/{key}", delete_album, methods=["DELETE"]),
        Route("/api/sync-all", sync_all, methods=["POST"]),
        Route("/api/runs", get_runs, methods=["GET"]),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.runtime = runtime
    return app
