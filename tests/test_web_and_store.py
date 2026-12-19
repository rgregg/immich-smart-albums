"""Comprehensive tests for SQLite multi-album store, settings, and Web UI/API."""

from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

from immich_smart_albums.config import ImmichConfig
from immich_smart_albums.immich import ImmichClient
from immich_smart_albums.ledger import Ledger
from immich_smart_albums.web import create_app, import_yaml_if_needed

from .fake_immich import FakeImmichServer, make_asset

ALICE_ID = "11111111-1111-1111-1111-111111111111"
BOB_ID = "22222222-2222-2222-2222-222222222222"
ASSET_1 = "aaaa1111-1111-1111-1111-111111111111"
ASSET_2 = "aaaa2222-2222-2222-2222-222222222222"
ASSET_3 = "aaaa3333-3333-3333-3333-333333333333"
SECRET_API_KEY = "super-secret-immich-api-key-never-leak"


def _make_test_client(
    tmp_path: Path, server: FakeImmichServer, *, enable_scheduler: bool = True
) -> tuple[TestClient, Path]:
    state_path = tmp_path / "state.db"

    def _factory(cfg: ImmichConfig, api_key: str) -> ImmichClient:
        return ImmichClient(
            cfg.url,
            api_key,
            timeout=cfg.timeout,
            verify_ssl=cfg.verify_ssl,
            http_client=server.build_http_client(cfg.url),
        )

    app = create_app(
        immich_config=ImmichConfig(url="https://photos.example.com"),
        api_key=SECRET_API_KEY,
        state_path=state_path,
        client_factory=_factory,
        enable_scheduler=enable_scheduler,
        heartbeat_interval_seconds=0.2,
    )
    return TestClient(app), state_path


def test_sqlite_album_crud_settings_ledger_preservation_and_yaml_import(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"

    with Ledger(db_path) as ledger:
        # Default settings
        s0 = ledger.get_app_settings()
        assert s0.schedule_enabled is True
        assert s0.schedule_time == "03:00"
        assert s0.run_on_startup is False

        # Update settings
        s1 = ledger.update_app_settings(
            schedule_enabled=False, schedule_time="04:30", run_on_startup=True
        )
        assert s1.schedule_enabled is False
        assert s1.schedule_time == "04:30"
        assert s1.run_on_startup is True

        # Create two albums with colliding names -> unique keys allocated
        a1 = ledger.create_smart_album(name="Family Highlights", people=[ALICE_ID])
        a2 = ledger.create_smart_album(name="Family Highlights", people=[BOB_ID])
        assert a1.key == "family-highlights"
        assert a2.key == "family-highlights-2"

        # Record ledger assets under a1.key, then rename a1 -> key & ledger preserved!
        ledger.record_assets(a1.key, [ASSET_1, ASSET_2], album_id="alb-1", source="synced")
        updated = ledger.update_smart_album(a1.key, name="Renamed Highlights", match_mode="all")
        assert updated.key == a1.key
        assert updated.name == "Renamed Highlights"
        assert updated.match_mode == "all"
        assert ledger.get_recorded_asset_ids(a1.key) == {ASSET_1, ASSET_2}

        # Delete without clear_ledger keeps added_assets intact
        assert ledger.delete_smart_album(a1.key, clear_ledger=False) is True
        assert ledger.get_recorded_asset_ids(a1.key) == {ASSET_1, ASSET_2}

        # Delete WITH clear_ledger wipes added_assets for that key
        ledger.record_assets(a2.key, [ASSET_3], album_id="alb-2", source="synced")
        assert ledger.delete_smart_album(a2.key, clear_ledger=True) is True
        assert ledger.get_recorded_asset_ids(a2.key) == set()

    # YAML import on empty DB
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
immich:
  url: https://photos.example.com
schedule:
  time: "05:15"
  run_on_startup: true
albums:
  - key: imported-album
    name: Imported Album
    people: [Alice]
""",
        encoding="utf-8",
    )
    fresh_db = tmp_path / "fresh.db"
    assert import_yaml_if_needed(fresh_db, cfg_file) == 1
    # Running a second time does not duplicate
    assert import_yaml_if_needed(fresh_db, cfg_file) == 0
    with Ledger(fresh_db) as ledger:
        albums = ledger.list_smart_albums()
        assert len(albums) == 1
        assert albums[0].key == "imported-album"
        assert ledger.get_app_settings().schedule_time == "05:15"


def test_web_ui_healthz_status_and_settings(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    client, _ = _make_test_client(tmp_path, server)

    with client:
        # Root HTML renders and never leaks API key
        home = client.get("/")
        assert home.status_code == 200
        assert "Immich Smart Albums" in home.text
        assert SECRET_API_KEY not in home.text

        # Static assets served cleanly
        assert client.get("/static/app.js").status_code == 200
        assert client.get("/static/styles.css").status_code == 200

        # /healthz
        hz = client.get("/healthz")
        assert hz.status_code == 200
        hz_data = hz.json()
        assert hz_data["status"] == "ok"
        assert hz_data["db"] == "ok"
        assert hz_data["scheduler"]["running"] is True

        # /api/status
        st = client.get("/api/status")
        assert st.status_code == 200
        st_data = st.json()
        assert st_data["immich"]["connected"] is True
        assert st_data["immich"]["version"] == "v3.4.1"
        assert SECRET_API_KEY not in st.text

        # /api/settings update + validation
        bad = client.put("/api/settings", json={"schedule_time": "99:99"})
        assert bad.status_code == 400

        upd = client.put(
            "/api/settings",
            json={
                "schedule_enabled": True,
                "schedule_time": "04:15",
                "run_on_startup": False,
            },
        )
        assert upd.status_code == 200
        assert upd.json()["settings"]["schedule_time"] == "04:15"
        assert upd.json()["next_run_at"] is not None


def test_thumbnail_proxies_validate_uuid_and_never_leak_api_key(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset(ASSET_1, people=[ALICE_ID]))
    client, _ = _make_test_client(tmp_path, server, enable_scheduler=False)

    with client:
        # People list returns proxy thumbnail URLs
        resp = client.get("/api/immich/people")
        assert resp.status_code == 200
        people = resp.json()["people"]
        assert len(people) == 1
        assert people[0]["id"] == ALICE_ID
        assert people[0]["thumbnailUrl"] == f"/api/immich/people/{ALICE_ID}/thumbnail"

        # Valid person thumbnail proxies cleanly with Cache-Control
        pt = client.get(f"/api/immich/people/{ALICE_ID}/thumbnail")
        assert pt.status_code == 200
        assert pt.headers["content-type"].startswith("image/jpeg")
        assert "max-age=" in pt.headers["cache-control"]
        assert pt.content.startswith(b"\xff\xd8")

        # Valid asset thumbnail proxies cleanly
        at = client.get(f"/api/immich/assets/{ASSET_1}/thumbnail")
        assert at.status_code == 200
        assert at.headers["content-type"].startswith("image/webp")
        assert at.content.startswith(b"RIFF")

        # Missing UUID -> 404
        assert (
            client.get(
                "/api/immich/people/99999999-9999-9999-9999-999999999999/thumbnail"
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/immich/assets/99999999-9999-9999-9999-999999999999/thumbnail"
            ).status_code
            == 404
        )

        # Invalid UUID / path traversal attempts -> 400 and ZERO requests forwarded to Immich!
        before_count = len(server.requests_log)
        for bad_path in (
            "/api/immich/people/not-a-uuid/thumbnail",
            "/api/immich/people/..%2F..%2Fserver%2Fconfig/thumbnail",
            "/api/immich/people/a/b/thumbnail",
            "/api/immich/assets/not-a-uuid/thumbnail",
            "/api/immich/assets/..%2Falbums/thumbnail",
            f"/api/immich/assets/{ASSET_1}/thumbnail?size=original",
        ):
            r = client.get(bad_path)
            assert r.status_code == 400, f"Expected 400 for {bad_path}, got {r.status_code}"
            assert SECRET_API_KEY not in r.text
        assert len(server.requests_log) == before_count


def test_web_api_preview_dry_run_sync_removal_and_reset_ledger(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_person(BOB_ID, "Bob")
    server.add_asset(
        make_asset(ASSET_1, people=[ALICE_ID], file_created_at="2024-03-10T10:00:00.000Z")
    )
    server.add_asset(
        make_asset(ASSET_2, people=[BOB_ID], file_created_at="2025-07-20T12:00:00.000Z")
    )
    server.add_asset(
        make_asset(
            ASSET_3,
            people=[ALICE_ID],
            is_archived=True,
            visibility="archive",
            file_created_at="2025-08-01T12:00:00.000Z",
        )
    )
    server.add_album("existing-alb-id", "Existing Vacation", [])

    client, state_path = _make_test_client(tmp_path, server, enable_scheduler=False)

    with client:
        # Immich albums list
        imm_albums = client.get("/api/immich/albums")
        assert imm_albums.status_code == 200
        assert imm_albums.json()["albums"][0]["albumName"] == "Existing Vacation"

        # 1. Unsaved dry-run preview via POST /api/albums/preview
        prev = client.post(
            "/api/albums/preview",
            json={
                "name": "Family Highlights",
                "people": [ALICE_ID, BOB_ID],
                "match_mode": "any",
                "media_type": "image",
                "include_archived": False,
                "include_hidden": False,
                "max_age_years": 10,
            },
        )
        assert prev.status_code == 200
        pdata = prev.json()["preview"]
        assert pdata["would_create"] is True
        assert pdata["matched_count"] == 2  # excludes archived ASSET_3
        assert pdata["new_to_add_count"] == 2
        assert pdata["oldest_new_date"] == "2024-03-10T10:00:00.000Z"
        assert pdata["newest_new_date"] == "2025-07-20T12:00:00.000Z"
        assert len(pdata["sample_new_assets"]) == 2
        assert pdata["sample_new_assets"][0]["thumbnailUrl"].startswith(
            "/api/immich/assets/"
        )
        # Zero mutating calls to Immich and zero ledger writes!
        assert server.mutating_requests() == []
        with Ledger(state_path) as ledger:
            assert ledger.get_tracked_counts() == {}

        # 2. Save smart album via POST /api/albums
        created = client.post(
            "/api/albums",
            json={
                "name": "Family Highlights",
                "people": [ALICE_ID, BOB_ID],
            },
        )
        assert created.status_code == 201
        album_key = created.json()["album"]["key"]
        assert album_key == "family-highlights"

        # 3. Saved dry-run via POST /api/albums/{key}/dry-run makes zero mutations
        dr = client.post(f"/api/albums/{album_key}/dry-run")
        assert dr.status_code == 200
        assert dr.json()["result"]["new_to_add_count"] == 2
        assert server.mutating_requests() == []

        # 4. Live sync via POST /api/albums/{key}/sync
        s1 = client.post(f"/api/albums/{album_key}/sync")
        assert s1.status_code == 200
        res1 = s1.json()["result"]
        assert res1["added_count"] == 2
        assert res1["created_album"] is True
        immich_album_id = res1["album_id"]
        assert set(server.album_assets[immich_album_id]) == {ASSET_1, ASSET_2}
        assert s1.json()["album"]["tracked_count"] == 2

        # 5. User manually removes ASSET_1 from Immich album -> next sync skips it!
        server.remove_asset_from_album(immich_album_id, ASSET_1)
        s2 = client.post(f"/api/albums/{album_key}/sync")
        assert s2.status_code == 200
        res2 = s2.json()["result"]
        assert res2["matched_count"] == 2
        assert res2["already_in_album_count"] == 1
        assert res2["skipped_ledger_count"] == 1
        assert res2["added_count"] == 0
        assert server.album_assets[immich_album_id] == [ASSET_2]

        # 6. GET /api/runs shows both runs newest-first
        runs = client.get(f"/api/runs?album_key={album_key}&limit=10")
        assert runs.status_code == 200
        runs_list = runs.json()["runs"]
        assert len(runs_list) == 2
        assert runs_list[0]["skipped_ledger_count"] == 1
        assert runs_list[1]["added_count"] == 2

        # 7. Sync-all runs enabled albums only
        created_disabled = client.post(
            "/api/albums",
            json={
                "name": "Paused Album",
                "people": [ALICE_ID],
                "enabled": False,
            },
        )
        assert created_disabled.status_code == 201
        sa = client.post("/api/sync-all")
        assert sa.status_code == 200
        assert sa.json()["total_albums"] == 1
        assert sa.json()["succeeded"] == 1

        # 8. Reset ledger requires explicit {"confirm": true}
        bad_reset = client.post(f"/api/albums/{album_key}/reset-ledger", json={})
        assert bad_reset.status_code == 400
        bad_reset2 = client.post(
            f"/api/albums/{album_key}/reset-ledger", json={"confirm": False}
        )
        assert bad_reset2.status_code == 400

        good_reset = client.post(
            f"/api/albums/{album_key}/reset-ledger", json={"confirm": True}
        )
        assert good_reset.status_code == 200
        assert good_reset.json()["removed_count"] == 2

        # After reset, ASSET_1 can be added again on next sync!
        s3 = client.post(f"/api/albums/{album_key}/sync")
        assert s3.status_code == 200
        assert s3.json()["result"]["added_count"] == 1
        assert set(server.album_assets[immich_album_id]) == {ASSET_1, ASSET_2}

        # 9. Update album via PUT /api/albums/{key} preserves key and ledger
        upd = client.put(
            f"/api/albums/{album_key}",
            json={"name": "Family Highlights Renamed", "enabled": False},
        )
        assert upd.status_code == 200
        assert upd.json()["album"]["key"] == album_key
        assert upd.json()["album"]["name"] == "Family Highlights Renamed"
        assert upd.json()["album"]["enabled"] is False
        assert upd.json()["album"]["tracked_count"] == 2

        # 10. Delete rule does NOT delete the Immich album
        del_resp = client.delete(f"/api/albums/{album_key}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True
        assert del_resp.json()["ledger_cleared"] is False
        assert immich_album_id in server.albums

        # 11. Delete paused album WITH clear_ledger=true clears its ledger
        paused_key = created_disabled.json()["album"]["key"]
        with Ledger(state_path) as ledger:
            ledger.record_assets(paused_key, [ASSET_1], album_id="x", source="synced")
        del_clear = client.delete(f"/api/albums/{paused_key}?clear_ledger=true")
        assert del_clear.status_code == 200
        assert del_clear.json()["ledger_cleared"] is True
        with Ledger(state_path) as ledger:
            assert ledger.get_recorded_asset_ids(paused_key) == set()


def test_people_cache_and_refresh_param(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    client, _ = _make_test_client(tmp_path, server, enable_scheduler=False)

    with client:
        r1 = client.get("/api/immich/people")
        assert r1.status_code == 200
        assert r1.json()["cached"] is False
        assert len(r1.json()["people"]) == 1

        # Add a second person on the server; cached response still returns 1
        server.add_person(BOB_ID, "Bob")
        r2 = client.get("/api/immich/people")
        assert r2.status_code == 200
        assert r2.json()["cached"] is True
        assert len(r2.json()["people"]) == 1

        # ?refresh=1 fetches fresh list
        r3 = client.get("/api/immich/people?refresh=1")
        assert r3.status_code == 200
        assert r3.json()["cached"] is False
        assert len(r3.json()["people"]) == 2

