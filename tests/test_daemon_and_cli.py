"""Tests for daemon scheduling, heartbeat healthcheck, and CLI flags."""

from __future__ import annotations

import os
import signal
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from immich_smart_albums import cli
from immich_smart_albums.config import ScheduleConfig
from immich_smart_albums.daemon import (
    check_health,
    compute_next_run,
    heartbeat_path_for_state,
    run_daemon,
    write_heartbeat,
)
from immich_smart_albums.immich import ImmichClient

from .fake_immich import FakeImmichServer, make_asset


def test_compute_next_run_daily_and_interval() -> None:
    tz = ZoneInfo("America/Los_Angeles")
    before = datetime(2026, 5, 10, 2, 15, 0, tzinfo=tz)
    after = datetime(2026, 5, 10, 3, 0, 0, tzinfo=tz)

    daily = ScheduleConfig(time="03:00")
    assert compute_next_run(before, daily) == datetime(2026, 5, 10, 3, 0, 0, tzinfo=tz)
    assert compute_next_run(after, daily) == datetime(2026, 5, 11, 3, 0, 0, tzinfo=tz)

    interval = ScheduleConfig(time=None, interval_minutes=90.0)
    assert compute_next_run(before, interval) == before + timedelta(minutes=90)


def test_healthcheck_db_and_heartbeat_freshness(tmp_path: Path) -> None:
    state_path = tmp_path / "state.db"
    hb_path = heartbeat_path_for_state(state_path)
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)

    # Without heartbeat: passes when not required, fails when required.
    ok, _ = check_health(state_path, heartbeat_path=hb_path, require_heartbeat=False, now=now)
    assert ok is True
    ok, msg = check_health(state_path, heartbeat_path=hb_path, require_heartbeat=True, now=now)
    assert ok is False
    assert "not found" in msg

    # Fresh heartbeat: passes.
    write_heartbeat(hb_path, last_sync_status="ok", now=now - timedelta(seconds=30))
    ok, _ = check_health(
        state_path,
        heartbeat_path=hb_path,
        require_heartbeat=True,
        max_age_seconds=180,
        now=now,
    )
    assert ok is True

    # Stale heartbeat: fails.
    write_heartbeat(hb_path, last_sync_status="ok", now=now - timedelta(seconds=600))
    ok, msg = check_health(
        state_path,
        heartbeat_path=hb_path,
        require_heartbeat=True,
        max_age_seconds=180,
        now=now,
    )
    assert ok is False
    assert "stale" in msg


def test_daemon_runs_on_startup_writes_heartbeat_and_stops_on_sigterm(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state.db"
    runs: list[int] = []
    ran_event = threading.Event()

    def fake_sync() -> bool:
        runs.append(1)
        ran_event.set()
        return True

    def trigger_stop() -> None:
        ran_event.wait(timeout=5.0)
        os.kill(os.getpid(), signal.SIGTERM)

    stopper = threading.Thread(target=trigger_stop, daemon=True)
    stopper.start()

    rc = run_daemon(
        ScheduleConfig(time=None, interval_minutes=60.0, run_on_startup=True),
        fake_sync,
        state_path,
        heartbeat_interval_seconds=0.1,
    )
    stopper.join(timeout=2.0)

    assert rc == 0
    assert len(runs) == 1
    assert heartbeat_path_for_state(state_path).is_file()
    ok, _ = check_health(state_path, require_heartbeat=True)
    assert ok is True


def test_cli_list_people_and_once_dry_run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = FakeImmichServer()
    server.add_person("22222222-2222-2222-2222-222222222222", "Bob")
    server.add_person("11111111-1111-1111-1111-111111111111", "Alice")
    server.add_person("33333333-3333-3333-3333-333333333333", "")  # unnamed
    server.add_person("44444444-4444-4444-4444-444444444444", "Hidden", is_hidden=True)
    server.add_asset(make_asset("a1", people=["11111111-1111-1111-1111-111111111111"]))

    def _patched_client(
        base_url: str,
        api_key: str,
        *,
        timeout: float = 30.0,
        verify_ssl: bool = True,
    ) -> ImmichClient:
        return ImmichClient(
            base_url,
            api_key,
            timeout=timeout,
            verify_ssl=verify_ssl,
            http_client=server.build_http_client(base_url),
        )

    monkeypatch.setattr(cli, "ImmichClient", _patched_client)
    monkeypatch.setenv("IMMICH_API_KEY", "test-token")
    monkeypatch.setenv("IMMICH_URL", "https://photos.example.com")

    rc = cli.main(["--list-people", "--config", str(tmp_path / "missing.yaml")])
    assert rc == 0
    out = capsys.readouterr().out
    assert out.index("Alice") < out.index("Bob")
    assert "Hidden" not in out

    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text(
        """
immich:
  url: https://photos.example.com
albums:
  - name: Family Highlights
    people: [Alice]
""",
        encoding="utf-8",
    )
    state_path = tmp_path / "state.db"

    rc_dry = cli.main(
        ["--config", str(cfg_path), "--state", str(state_path), "--once", "--dry-run"]
    )
    assert rc_dry == 0
    assert server.mutating_requests() == []
    assert not state_path.exists()

    rc_live = cli.main(
        ["--config", str(cfg_path), "--state", str(state_path), "--once"]
    )
    assert rc_live == 0
    assert state_path.is_file()

    rc_hc = cli.main(["--state", str(state_path), "--healthcheck"])
    assert rc_hc == 0


def test_cli_rejects_daemon_with_dry_run(tmp_path: Path) -> None:
    rc = cli.main(["--daemon", "--dry-run", "--config", str(tmp_path / "c.yaml")])
    assert rc == 2
