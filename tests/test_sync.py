"""Comprehensive tests for smart album sync, ledger, pagination, and filters."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from immich_smart_albums.config import AlbumConfig
from immich_smart_albums.immich import ImmichAPIError, ImmichClient
from immich_smart_albums.ledger import Ledger
from immich_smart_albums.sync import (
    subtract_years_utc,
    sync_album,
)

from .fake_immich import FakeImmichServer, make_asset

ALICE_ID = "11111111-1111-1111-1111-111111111111"
BOB_ID = "22222222-2222-2222-2222-222222222222"
CHARLIE_ID = "33333333-3333-3333-3333-333333333333"
DUPLICATE_ALICE_ID = "44444444-4444-4444-4444-444444444444"
HIDDEN_ALICE_ID = "55555555-5555-5555-5555-555555555555"


def _make_client(server: FakeImmichServer) -> ImmichClient:
    return ImmichClient(
        "https://photos.example.com",
        "test-api-key",
        http_client=server.build_http_client(),
    )


def test_or_match_unions_and_deduplicates_across_people(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_person(BOB_ID, "Bob")
    server.add_asset(make_asset("a1", people=[ALICE_ID]))
    server.add_asset(make_asset("a2", people=[BOB_ID]))
    server.add_asset(make_asset("a3", people=[ALICE_ID, BOB_ID]))
    server.add_asset(make_asset("a4", people=[CHARLIE_ID]))

    cfg = AlbumConfig(
        key="family-highlights",
        name="Family Highlights",
        people=("alice", "BOB"),  # case-insensitive name matching
        match="any",
    )

    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(
            cfg,
            client,
            ledger,
            now=datetime(2026, 6, 1, tzinfo=timezone.utc),
        )

    assert res.ok
    assert res.created_album is True
    assert res.matched_count == 3
    assert res.added_count == 3
    assert res.album_id is not None
    assert set(server.album_assets[res.album_id]) == {"a1", "a2", "a3"}

    # Verify two separate per-person search calls were made for OR mode.
    search_bodies = [
        body for m, p, body in server.requests_log if m == "POST" and p == "/api/search/metadata"
    ]
    assert [b["personIds"] for b in search_bodies if b] == [[ALICE_ID], [BOB_ID]]


def test_and_match_requires_all_people(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_person(BOB_ID, "Bob")
    server.add_asset(make_asset("a1", people=[ALICE_ID]))
    server.add_asset(make_asset("a2", people=[BOB_ID]))
    server.add_asset(make_asset("a3", people=[ALICE_ID, BOB_ID]))

    cfg = AlbumConfig(
        key="together",
        name="Alice & Bob",
        people=("Alice", "Bob"),
        match="all",
    )

    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(
            cfg, client, ledger, now=datetime(2026, 6, 1, tzinfo=timezone.utc)
        )

    assert res.ok
    assert res.matched_count == 1
    assert res.added_count == 1
    assert res.album_id is not None
    assert server.album_assets[res.album_id] == ["a3"]

    search_bodies = [
        body for m, p, body in server.requests_log if m == "POST" and p == "/api/search/metadata"
    ]
    assert [b["personIds"] for b in search_bodies if b] == [[ALICE_ID, BOB_ID]]


def test_full_pagination_across_multiple_pages_and_people_pages(tmp_path: Path) -> None:
    server = FakeImmichServer(search_page_size=3, people_page_size=2)
    server.add_person("00000000-0000-0000-0000-000000000001", "P1")
    server.add_person("00000000-0000-0000-0000-000000000002", "P2")
    server.add_person(ALICE_ID, "Alice")  # On page 2 of /api/people!

    for idx in range(10):
        server.add_asset(make_asset(f"img-{idx:02d}", people=[ALICE_ID]))

    cfg = AlbumConfig(key="paged", name="Paged Album", people=("Alice",))
    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(
            cfg, client, ledger, now=datetime(2026, 6, 1, tzinfo=timezone.utc)
        )

    assert res.ok
    assert res.matched_count == 10
    assert res.added_count == 10
    search_pages = [
        body["page"]
        for m, p, body in server.requests_log
        if m == "POST" and p == "/api/search/metadata" and body
    ]
    assert search_pages == [1, 2, 3, 4]


def test_pagination_loop_guard_raises_error() -> None:
    server = FakeImmichServer(search_page_size=2, force_pagination_loop=True)
    server.add_asset(make_asset("img-1", people=[ALICE_ID]))
    server.add_asset(make_asset("img-2", people=[ALICE_ID]))
    server.add_asset(make_asset("img-3", people=[ALICE_ID]))

    with _make_client(server) as client:
        with pytest.raises(ImmichAPIError, match="Pagination loop"):
            client.search_metadata({"personIds": [ALICE_ID]})


@pytest.mark.parametrize("leaky", [False, True])
def test_media_type_and_archived_hidden_locked_trashed_exclusion(
    tmp_path: Path, leaky: bool
) -> None:
    """Verify both server-side query filters AND client-side defense-in-depth."""
    server = FakeImmichServer(leaky_search_filters=leaky)
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("good-photo", people=[ALICE_ID], asset_type="IMAGE", visibility="timeline"))
    server.add_asset(make_asset("video-item", people=[ALICE_ID], asset_type="VIDEO", visibility="timeline"))
    server.add_asset(make_asset("archived-item", people=[ALICE_ID], asset_type="IMAGE", is_archived=True, visibility="archive"))
    server.add_asset(make_asset("archived-flag-only", people=[ALICE_ID], asset_type="IMAGE", is_archived=True, visibility="timeline"))
    server.add_asset(make_asset("hidden-item", people=[ALICE_ID], asset_type="IMAGE", visibility="hidden"))
    server.add_asset(make_asset("locked-item", people=[ALICE_ID], asset_type="IMAGE", visibility="locked"))
    server.add_asset(make_asset("trashed-item", people=[ALICE_ID], asset_type="IMAGE", is_trashed=True, visibility="timeline"))

    cfg = AlbumConfig(
        key="clean-photos",
        name="Clean Photos",
        people=("Alice",),
        media_type="image",
        include_archived=False,
        include_hidden=False,
    )

    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(
            cfg, client, ledger, now=datetime(2026, 6, 1, tzinfo=timezone.utc)
        )

    assert res.ok
    assert res.matched_count == 1
    assert res.album_id is not None
    assert server.album_assets[res.album_id] == ["good-photo"]

    # Confirm default query passes visibility="timeline" and type="IMAGE".
    search_bodies = [
        body for m, p, body in server.requests_log if m == "POST" and p == "/api/search/metadata"
    ]
    assert search_bodies[0]["visibility"] == "timeline"
    assert search_bodies[0]["type"] == "IMAGE"


def test_include_archived_includes_archived_but_excludes_hidden_and_trashed(
    tmp_path: Path,
) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("timeline-img", people=[ALICE_ID], visibility="timeline"))
    server.add_asset(make_asset("archived-img", people=[ALICE_ID], is_archived=True, visibility="archive"))
    server.add_asset(make_asset("hidden-img", people=[ALICE_ID], visibility="hidden"))
    server.add_asset(make_asset("trashed-img", people=[ALICE_ID], is_trashed=True, visibility="timeline"))

    cfg = AlbumConfig(
        key="with-archived",
        name="With Archived",
        people=("Alice",),
        include_archived=True,
        include_hidden=False,
    )

    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(
            cfg, client, ledger, now=datetime(2026, 6, 1, tzinfo=timezone.utc)
        )

    assert res.ok
    assert res.album_id is not None
    assert set(server.album_assets[res.album_id]) == {"timeline-img", "archived-img"}


def test_subtract_years_utc_handles_feb_29_safely() -> None:
    leap_day = datetime(2024, 2, 29, 15, 30, 0, tzinfo=timezone.utc)
    assert subtract_years_utc(leap_day, 1) == datetime(2023, 2, 28, 15, 30, 0, tzinfo=timezone.utc)
    assert subtract_years_utc(leap_day, 10) == datetime(2014, 2, 28, 15, 30, 0, tzinfo=timezone.utc)
    assert subtract_years_utc(leap_day, 4) == datetime(2020, 2, 29, 15, 30, 0, tzinfo=timezone.utc)


def test_rolling_max_age_years_cutoff(tmp_path: Path) -> None:
    server = FakeImmichServer(leaky_search_filters=True)
    server.add_person(ALICE_ID, "Alice")
    # Cutoff on 2024-02-29 minus 10 years -> 2014-02-28T12:00:00Z
    server.add_asset(make_asset("too-old", people=[ALICE_ID], file_created_at="2014-02-28T11:59:59.000Z"))
    server.add_asset(make_asset("exact-cutoff", people=[ALICE_ID], file_created_at="2014-02-28T12:00:00.000Z"))
    server.add_asset(make_asset("recent", people=[ALICE_ID], file_created_at="2024-02-29T10:00:00.000Z"))

    cfg = AlbumConfig(key="rolling", name="Rolling 10y", people=("Alice",), max_age_years=10)
    run_now = datetime(2024, 2, 29, 12, 0, 0, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(cfg, client, ledger, now=run_now)

    assert res.ok
    assert res.album_id is not None
    assert set(server.album_assets[res.album_id]) == {"exact-cutoff", "recent"}
    search_bodies = [
        body for m, p, body in server.requests_log if m == "POST" and p == "/api/search/metadata"
    ]
    assert search_bodies[0]["takenAfter"] == "2014-02-28T12:00:00.000Z"


def test_ledger_prevents_readding_manually_removed_photo(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("p1", people=[ALICE_ID]))
    server.add_asset(make_asset("p2", people=[ALICE_ID]))

    cfg = AlbumConfig(key="family", name="Family Highlights", people=("Alice",))
    db_path = tmp_path / "state.db"
    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(db_path) as ledger:
        res1 = sync_album(cfg, client, ledger, now=run_now)
        assert res1.ok and res1.added_count == 2
        album_id = res1.album_id
        assert album_id is not None

        # User manually removes p1 from the album in Immich.
        server.remove_asset_from_album(album_id, "p1")
        assert server.album_assets[album_id] == ["p2"]

        # Next run must NOT re-add p1.
        res2 = sync_album(cfg, client, ledger, now=run_now)
        assert res2.ok
        assert res2.matched_count == 2
        assert res2.skipped_existing_count == 1
        assert res2.skipped_ledger_count == 1
        assert res2.added_count == 0
        assert server.album_assets[album_id] == ["p2"]


def test_late_face_tagging_picks_up_photo_on_future_run(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("tagged-early", people=[ALICE_ID]))
    server.add_asset(make_asset("untagged-initially", people=[]))

    cfg = AlbumConfig(key="family", name="Family Highlights", people=("Alice",))
    db_path = tmp_path / "state.db"
    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(db_path) as ledger:
        res1 = sync_album(cfg, client, ledger, now=run_now)
        assert res1.ok and res1.added_count == 1
        assert "untagged-initially" not in ledger.get_recorded_asset_ids("family")
        assert res1.album_id is not None

        # Later, Immich face recognition or the user tags Alice on the second photo.
        server.tag_person_on_asset("untagged-initially", ALICE_ID)

        res2 = sync_album(cfg, client, ledger, now=run_now)
        assert res2.ok
        assert res2.matched_count == 2
        assert res2.skipped_existing_count == 1
        assert res2.added_count == 1
        assert set(server.album_assets[res1.album_id]) == {
            "tagged-early",
            "untagged-initially",
        }


@pytest.mark.parametrize("embed_in_get", [False, True])
def test_seeds_existing_album_assets_so_later_removal_is_respected(
    tmp_path: Path, embed_in_get: bool
) -> None:
    server = FakeImmichServer(embed_album_assets_in_get=embed_in_get)
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("preexisting", people=[ALICE_ID]))
    server.add_asset(make_asset("new-match", people=[ALICE_ID]))
    album_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    server.add_album(album_id, "Family Highlights", asset_ids=["preexisting"])

    cfg = AlbumConfig(key="family", name="Family Highlights", people=("Alice",))
    db_path = tmp_path / "state.db"
    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(db_path) as ledger:
        res1 = sync_album(cfg, client, ledger, now=run_now)
        assert res1.ok
        assert res1.album_existed is True
        assert res1.seeded_existing_count == 1
        assert res1.skipped_existing_count == 1
        assert res1.added_count == 1
        assert ledger.get_recorded_asset_ids("family") == {"preexisting", "new-match"}

        # User later removes the pre-existing photo from the album.
        server.remove_asset_from_album(album_id, "preexisting")

        res2 = sync_album(cfg, client, ledger, now=run_now)
        assert res2.ok
        assert res2.skipped_existing_count == 1
        assert res2.skipped_ledger_count == 1
        assert res2.added_count == 0
        assert server.album_assets[album_id] == ["new-match"]


def test_batching_over_500_and_partial_failure_handling(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    total_assets = 1120
    for idx in range(total_assets):
        server.add_asset(make_asset(f"asset-{idx:04d}", people=[ALICE_ID]))

    # Inject two failed asset additions and one duplicate response.
    server.failing_asset_adds["asset-0010"] = "no_permission"
    server.failing_asset_adds["asset-0600"] = "not_found"

    cfg = AlbumConfig(key="big-album", name="Big Album", people=("Alice",))
    db_path = tmp_path / "state.db"
    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(db_path) as ledger:
        res1 = sync_album(cfg, client, ledger, now=run_now, batch_size=500)
        assert not res1.ok
        assert res1.status == "partial_error"
        assert res1.added_count == total_assets - 2
        assert res1.failed_add_count == 2

        recorded = ledger.get_recorded_asset_ids("big-album")
        assert len(recorded) == total_assets - 2
        assert "asset-0010" not in recorded
        assert "asset-0600" not in recorded

        # Verify PUT /api/albums/{id}/assets was called in 3 batches: 500, 500, 120.
        put_sizes = [
            len(body["ids"])
            for m, p, body in server.requests_log
            if m == "PUT" and p.endswith("/assets") and body
        ]
        assert put_sizes == [500, 500, 120]

        # Once transient failures clear, next run retries ONLY the two failed assets.
        server.failing_asset_adds.clear()
        res2 = sync_album(cfg, client, ledger, now=run_now, batch_size=500)
        assert res2.ok
        assert res2.added_count == 2
        assert len(ledger.get_recorded_asset_ids("big-album")) == total_assets


def test_duplicate_response_is_recorded_in_ledger(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("dup-asset", people=[ALICE_ID]))
    # Simulate Immich returning error="duplicate" on PUT even if not seen earlier.
    server.failing_asset_adds["dup-asset"] = "duplicate"

    cfg = AlbumConfig(key="dup-test", name="Dup Test", people=("Alice",))
    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(cfg, client, ledger, now=datetime(2026, 6, 1, tzinfo=timezone.utc))
        assert res.ok
        assert res.added_count == 1
        assert "dup-asset" in ledger.get_recorded_asset_ids("dup-test")


def test_dry_run_makes_zero_mutating_http_requests_and_zero_db_writes(
    tmp_path: Path,
) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("old-new", people=[ALICE_ID], file_created_at="2020-01-05T00:00:00.000Z"))
    server.add_asset(make_asset("fresh-new", people=[ALICE_ID], file_created_at="2026-05-20T08:30:00.000Z"))

    cfg = AlbumConfig(key="dry-album", name="Dry Album", people=("Alice",))
    db_path = tmp_path / "nonexistent" / "state.db"

    with _make_client(server) as client, Ledger(db_path, read_only=True) as ledger:
        res = sync_album(
            cfg,
            client,
            ledger,
            dry_run=True,
            now=datetime(2026, 6, 1, tzinfo=timezone.utc),
        )

    assert res.ok
    assert res.dry_run is True
    assert res.would_create is True
    assert res.matched_count == 2
    assert res.candidate_add_count == 2
    assert res.added_count == 0
    assert res.oldest_addition_at == "2020-01-05T00:00:00.000Z"
    assert res.newest_addition_at == "2026-05-20T08:30:00.000Z"
    assert server.mutating_requests() == []
    assert not db_path.exists()
    assert not db_path.parent.exists()


def test_dry_run_reads_existing_ledger_without_writing(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_asset(make_asset("in-album", people=[ALICE_ID]))
    server.add_asset(make_asset("removed-earlier", people=[ALICE_ID]))
    server.add_asset(make_asset("brand-new", people=[ALICE_ID]))
    album_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    server.add_album(album_id, "Family Highlights", asset_ids=["in-album"])

    db_path = tmp_path / "state.db"
    with Ledger(db_path) as rw_ledger:
        rw_ledger.record_assets(
            "family", ["removed-earlier"], album_id=album_id, source="synced"
        )
        runs_before = rw_ledger.list_sync_runs()

    cfg = AlbumConfig(key="family", name="Family Highlights", people=("Alice",))
    with _make_client(server) as client, Ledger(db_path, read_only=True) as ro_ledger:
        res = sync_album(
            cfg,
            client,
            ro_ledger,
            dry_run=True,
            now=datetime(2026, 6, 1, tzinfo=timezone.utc),
        )

    assert res.ok
    assert res.album_existed is True
    assert res.matched_count == 3
    assert res.skipped_existing_count == 1
    assert res.skipped_ledger_count == 1
    assert res.candidate_add_count == 1
    assert server.mutating_requests() == []

    with Ledger(db_path) as check_ledger:
        # Confirm neither in-album seeding nor sync_runs was written during dry-run.
        assert check_ledger.get_recorded_asset_ids("family") == {"removed-earlier"}
        assert check_ledger.list_sync_runs() == runs_before


def test_missing_and_ambiguous_person_errors(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_person(DUPLICATE_ALICE_ID, "Alice")
    server.add_person(HIDDEN_ALICE_ID, "Bob", is_hidden=True)
    server.add_person(BOB_ID, "Bob", is_hidden=False)

    db_path = tmp_path / "state.db"
    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(db_path) as ledger:
        # Missing person -> clear error
        res_missing = sync_album(
            AlbumConfig(key="k1", name="A1", people=("Nobody",)),
            client,
            ledger,
            now=run_now,
        )
        assert not res_missing.ok
        assert res_missing.error is not None
        assert "Nobody" in res_missing.error

        # Ambiguous non-hidden person -> clear error suggesting UUID
        res_ambig = sync_album(
            AlbumConfig(key="k2", name="A2", people=("Alice",)),
            client,
            ledger,
            now=run_now,
        )
        assert not res_ambig.ok
        assert res_ambig.error is not None
        assert "UUID" in res_ambig.error
        assert ALICE_ID in res_ambig.error
        assert DUPLICATE_ALICE_ID in res_ambig.error

        # Disambiguating with explicit UUID succeeds!
        res_uuid = sync_album(
            AlbumConfig(key="k3", name="A3", people=(ALICE_ID,)),
            client,
            ledger,
            now=run_now,
        )
        assert res_uuid.ok

        # Hidden person with same name "Bob" does NOT cause ambiguity!
        res_bob = sync_album(
            AlbumConfig(key="k4", name="A4", people=("Bob",)),
            client,
            ledger,
            now=run_now,
        )
        assert res_bob.ok


def test_duplicate_album_names_and_create_if_missing_false(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_album("alb-1", "Dup Name")
    server.add_album("alb-2", "Dup Name")

    db_path = tmp_path / "state.db"
    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(db_path) as ledger:
        res_dup = sync_album(
            AlbumConfig(key="k1", name="Dup Name", people=("Alice",)),
            client,
            ledger,
            now=run_now,
        )
        assert not res_dup.ok
        assert res_dup.error is not None and "album_id" in res_dup.error

        res_override = sync_album(
            AlbumConfig(key="k2", name="Dup Name", album_id="alb-2", people=("Alice",)),
            client,
            ledger,
            now=run_now,
        )
        assert res_override.ok
        assert res_override.album_id == "alb-2"

        res_no_create = sync_album(
            AlbumConfig(
                key="k3",
                name="Does Not Exist",
                create_if_missing=False,
                people=("Alice",),
            ),
            client,
            ledger,
            now=run_now,
        )
        assert not res_no_create.ok
        assert res_no_create.error is not None
        assert "create_if_missing" in res_no_create.error
