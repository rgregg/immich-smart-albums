"""Daily scheduler, graceful shutdown, and heartbeat healthcheck for daemon mode."""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable

from .config import ScheduleConfig
from .ledger import Ledger

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 60.0
DEFAULT_HEARTBEAT_MAX_AGE_SECONDS = 300.0


def heartbeat_path_for_state(state_path: str | Path) -> Path:
    """Return the heartbeat file path colocated in the writable state directory."""
    env_override = os.environ.get("HEARTBEAT_PATH", "").strip()
    if env_override:
        return Path(env_override)
    return Path(state_path).parent / "heartbeat"


def write_heartbeat(
    path: Path,
    *,
    last_sync_status: str | None = None,
    next_run_at: datetime | None = None,
    now: datetime | None = None,
) -> None:
    """Atomically write the daemon heartbeat JSON file."""
    ts = now or datetime.now(timezone.utc)
    payload = {
        "timestamp": ts.astimezone(timezone.utc).isoformat(),
        "pid": os.getpid(),
        "mode": "daemon",
        "last_sync_status": last_sync_status,
        "next_run_at": next_run_at.isoformat() if next_run_at else None,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(".tmp")
    tmp_path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)


def check_health(
    state_path: str | Path,
    *,
    heartbeat_path: Path | None = None,
    require_heartbeat: bool = False,
    max_age_seconds: float = DEFAULT_HEARTBEAT_MAX_AGE_SECONDS,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Verify SQLite ledger is readable/writable and heartbeat (if present/required) is fresh."""
    try:
        with Ledger(state_path, read_only=False) as ledger:
            ledger.verify_read_write()
    except Exception as exc:
        return False, f"SQLite ledger healthcheck failed ({state_path}): {exc}"

    hb_path = heartbeat_path or heartbeat_path_for_state(state_path)
    if not hb_path.exists():
        if require_heartbeat:
            return False, f"Daemon heartbeat file not found: {hb_path}"
        return True, f"SQLite ledger healthy ({state_path}); no daemon heartbeat present."

    try:
        data = json.loads(hb_path.read_text(encoding="utf-8"))
        hb_ts = datetime.fromisoformat(str(data["timestamp"]))
        if hb_ts.tzinfo is None:
            hb_ts = hb_ts.replace(tzinfo=timezone.utc)
    except Exception as exc:
        return False, f"Daemon heartbeat file unreadable/invalid ({hb_path}): {exc}"

    check_now = now or datetime.now(timezone.utc)
    if check_now.tzinfo is None:
        check_now = check_now.replace(tzinfo=timezone.utc)
    age = (check_now - hb_ts.astimezone(timezone.utc)).total_seconds()
    if age > max_age_seconds:
        return (
            False,
            f"Daemon heartbeat is stale ({age:.0f}s old, max {max_age_seconds:.0f}s).",
        )

    return (
        True,
        f"Healthy: SQLite ledger OK and daemon heartbeat is fresh ({age:.0f}s old).",
    )


def compute_next_run(now: datetime, schedule: ScheduleConfig) -> datetime:
    """Compute the next scheduled run time in `now`'s timezone (or system local TZ)."""
    use_system_tz = now.tzinfo is None
    local_now = now.astimezone() if use_system_tz else now

    if schedule.interval_minutes is not None:
        return local_now + timedelta(minutes=schedule.interval_minutes)

    assert schedule.time is not None
    hour_str, minute_str = schedule.time.split(":")
    target_clock = time(int(hour_str), int(minute_str), 0)

    def _at_date(target_date: object) -> datetime:
        if use_system_tz:
            return datetime.combine(target_date, target_clock).astimezone()  # type: ignore[arg-type]
        return datetime.combine(target_date, target_clock, tzinfo=local_now.tzinfo)  # type: ignore[arg-type]

    today_candidate = _at_date(local_now.date())
    if today_candidate > local_now:
        return today_candidate

    tomorrow = local_now.date() + timedelta(days=1)
    return _at_date(tomorrow)


def _run_with_heartbeat(
    run_sync_once: Callable[[], bool],
    hb_path: Path,
    heartbeat_interval_seconds: float,
) -> bool:
    """Execute sync while periodically refreshing the heartbeat during long runs."""
    done = threading.Event()

    def _keepalive() -> None:
        while not done.wait(timeout=heartbeat_interval_seconds):
            try:
                write_heartbeat(hb_path, last_sync_status="running")
            except Exception:
                logger.exception("Failed to refresh heartbeat during sync pass.")

    worker = threading.Thread(target=_keepalive, daemon=True)
    worker.start()
    try:
        return _safe_run(run_sync_once)
    finally:
        done.set()
        worker.join(timeout=1.0)


def run_daemon(
    schedule: ScheduleConfig,
    run_sync_once: Callable[[], bool],
    state_path: str | Path,
    *,
    heartbeat_interval_seconds: float = DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
) -> int:
    """Run the sync callback on the configured schedule until SIGTERM or SIGINT."""
    stop_event = threading.Event()
    hb_path = heartbeat_path_for_state(state_path)

    def _handle_signal(signum: int, _frame: object) -> None:
        sig_name = signal.Signals(signum).name
        logger.info("Received %s; shutting down daemon gracefully.", sig_name)
        stop_event.set()

    prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
    prev_sigint = signal.signal(signal.SIGINT, _handle_signal)

    last_status: str | None = None
    try:
        # Ensure DB is initialized and write initial heartbeat immediately on startup.
        with Ledger(state_path, read_only=False) as ledger:
            ledger.verify_read_write()
        write_heartbeat(hb_path, last_sync_status="starting")

        if schedule.run_on_startup and not stop_event.is_set():
            logger.info("run_on_startup=true; running initial sync pass.")
            write_heartbeat(hb_path, last_sync_status="running")
            ok = _run_with_heartbeat(
                run_sync_once, hb_path, heartbeat_interval_seconds
            )
            last_status = "ok" if ok else "error"

        while not stop_event.is_set():
            next_run = compute_next_run(datetime.now(), schedule)
            logger.info("Next scheduled sync at %s", next_run.isoformat())
            write_heartbeat(hb_path, last_sync_status=last_status, next_run_at=next_run)

            while not stop_event.is_set():
                remaining = (next_run - datetime.now().astimezone()).total_seconds()
                if remaining <= 0:
                    break
                sleep_chunk = min(remaining, heartbeat_interval_seconds)
                if stop_event.wait(timeout=sleep_chunk):
                    break
                write_heartbeat(
                    hb_path, last_sync_status=last_status, next_run_at=next_run
                )

            if stop_event.is_set():
                break

            logger.info("Starting scheduled sync pass.")
            write_heartbeat(hb_path, last_sync_status="running")
            ok = _run_with_heartbeat(
                run_sync_once, hb_path, heartbeat_interval_seconds
            )
            last_status = "ok" if ok else "error"
            write_heartbeat(hb_path, last_sync_status=last_status)
    finally:
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGINT, prev_sigint)

    logger.info("Daemon exited cleanly.")
    return 0


def _safe_run(run_sync_once: Callable[[], bool]) -> bool:
    try:
        return run_sync_once()
    except Exception:
        logger.exception("Unhandled error during scheduled sync pass.")
        return False
