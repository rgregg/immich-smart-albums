"""Comprehensive tests for local photo curation, burst clustering, quality scoring, caching, async jobs, and safe rebuild."""

from __future__ import annotations

import io
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFilter
from starlette.testclient import TestClient

from immich_smart_albums.config import (
    SCREENSAVER_PRESET,
    AlbumConfig,
    ConfigError,
    CurationConfig,
    ImmichConfig,
    load_config,
)
from immich_smart_albums.curation import (
    _Candidate,
    _cluster_candidates,
    effective_dimensions,
    is_screenshot,
)
from immich_smart_albums.immich import ImmichClient
from immich_smart_albums.ledger import Ledger
from immich_smart_albums.quality import (
    AssetMetrics,
    analyze_thumbnail_bytes,
    perceptual_distance,
)
from immich_smart_albums.sync import rebuild_album, sync_album
from immich_smart_albums.web import create_app

from .fake_immich import FakeImmichServer, make_asset

ALICE_ID = "11111111-1111-1111-1111-111111111111"
BOB_ID = "22222222-2222-2222-2222-222222222222"


def _uid(seed: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"immich-test-{seed}"))


def _img_bytes(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_scene_a(*, shift_x: int = 0, shift_y: int = 0, bright_delta: int = 0) -> bytes:
    bg = tuple(max(0, min(255, c + bright_delta)) for c in (110, 140, 180))
    img = Image.new("RGB", (320, 240), bg)
    d = ImageDraw.Draw(img)
    d.rectangle(
        [20 + shift_x, 30 + shift_y, 140 + shift_x, 210 + shift_y],
        fill=(220, 70, 50),
        outline=(20, 20, 20),
        width=4,
    )
    d.ellipse(
        [160 + shift_x, 40 + shift_y, 300 + shift_x, 190 + shift_y],
        fill=(40, 180, 90),
        outline=(255, 255, 255),
        width=4,
    )
    return _img_bytes(img)


def _make_scene_a_blurred() -> bytes:
    img = Image.open(io.BytesIO(_make_scene_a()))
    return _img_bytes(img.filter(ImageFilter.GaussianBlur(radius=6)))


def _make_scene_b() -> bytes:
    img = Image.new("RGB", (320, 240), (30, 30, 40))
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, 320, 110], fill=(240, 220, 150))
    for i in range(-240, 320, 24):
        d.line([(i, 0), (i + 240, 240)], fill=(20, 80, 200), width=8)
    return _img_bytes(img)


def _make_scene_c() -> bytes:
    img = Image.new("RGB", (320, 240), (200, 200, 200))
    d = ImageDraw.Draw(img)
    d.polygon([(160, 20), (300, 220), (20, 220)], fill=(40, 60, 140))
    d.ellipse([120, 100, 200, 180], fill=(240, 180, 40))
    return _img_bytes(img)


def _make_scene_d() -> bytes:
    img = Image.new("RGB", (320, 240), (40, 90, 40))
    d = ImageDraw.Draw(img)
    for y in range(0, 240, 30):
        d.rectangle([0, y, 320, y + 15], fill=(180, 220, 140))
    d.rectangle([200, 20, 300, 220], fill=(50, 20, 20))
    return _img_bytes(img)


def _make_dark_bytes() -> bytes:
    return _img_bytes(Image.new("RGB", (320, 240), (8, 8, 10)))


def _make_blown_out_bytes() -> bytes:
    return _img_bytes(Image.new("RGB", (320, 240), (251, 251, 251)))


def _make_client(server: FakeImmichServer) -> ImmichClient:
    return ImmichClient(
        "https://photos.example.com",
        "test-api-key",
        http_client=server.build_http_client(),
    )


def _make_web_client(
    tmp_path: Path, server: FakeImmichServer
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
        api_key="secret-token",
        state_path=state_path,
        client_factory=_factory,
        enable_scheduler=False,
    )
    return TestClient(app), state_path


def _poll_until_done(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/api/jobs/{job_id}")
        assert resp.status_code == 200
        job = resp.json()["job"]
        if job["status"] in ("completed", "failed"):
            return job
        time.sleep(0.02)
    raise AssertionError(f"Job {job_id} did not finish within {timeout}s")


# ---------------------------------------------------------------------------
# 1. Local Image Quality & Perceptual Hashing
# ---------------------------------------------------------------------------


def test_quality_scoring_sharp_outscores_blurry_dark_and_blown_out() -> None:
    m_sharp = analyze_thumbnail_bytes("sharp", _make_scene_a())
    m_blur = analyze_thumbnail_bytes("blur", _make_scene_a_blurred())
    m_dark = analyze_thumbnail_bytes("dark", _make_dark_bytes())
    m_white = analyze_thumbnail_bytes("white", _make_blown_out_bytes())

    assert m_sharp.sharpness > 30.0
    assert m_sharp.quality_score > 50.0
    assert m_blur.sharpness < m_sharp.sharpness
    assert m_blur.quality_score < 35.0
    assert m_sharp.quality_score > m_blur.quality_score + 20.0
    assert m_dark.quality_score < 10.0
    assert m_white.quality_score < 10.0


def test_perceptual_hash_similarity_and_distinctness() -> None:
    m_a = analyze_thumbnail_bytes("a", _make_scene_a())
    m_a_same = analyze_thumbnail_bytes("a_same", _make_scene_a())
    m_a_shift = analyze_thumbnail_bytes("a_shift", _make_scene_a(shift_x=4, shift_y=2, bright_delta=8))
    m_a_blur = analyze_thumbnail_bytes("a_blur", _make_scene_a_blurred())
    m_b = analyze_thumbnail_bytes("b", _make_scene_b())
    m_c = analyze_thumbnail_bytes("c", _make_scene_c())

    assert perceptual_distance(m_a, m_a_same) == 0
    assert perceptual_distance(m_a, m_a_shift) <= 12
    assert perceptual_distance(m_a, m_a_blur) <= 8
    assert perceptual_distance(m_a, m_b) >= 22
    assert perceptual_distance(m_a, m_c) >= 22
    assert perceptual_distance(m_b, m_c) >= 22


# ---------------------------------------------------------------------------
# 2. Metadata Filters (screenshots, orientation + EXIF rotation, min dims, favorites, multi-person)
# ---------------------------------------------------------------------------


def test_screenshot_detection_preserves_partial_camera_exif() -> None:
    # Clear screenshots -> True
    assert is_screenshot(
        make_asset(
            _uid("ss1"),
            original_file_name="Screenshot 2026-01-01 at 10.00.00.png",
            original_mime_type="image/png",
            exif_info={},
        )
    )
    assert is_screenshot(
        make_asset(
            _uid("ss2"),
            original_file_name="IMG_4321.PNG",
            original_mime_type="image/png",
            exif_info={"make": None, "model": None},
        )
    )
    assert is_screenshot(
        make_asset(
            _uid("ss3"),
            original_file_name="meme.gif",
            original_mime_type="image/gif",
            exif_info={},
        )
    )

    # Legitimate camera photos with ONLY make OR ONLY model -> False (must NOT be dropped!)
    assert not is_screenshot(
        make_asset(
            _uid("cam1"),
            original_file_name="IMG_1001.JPG",
            original_mime_type="image/jpeg",
            exif_info={"make": "Canon", "model": None},
        )
    )
    assert not is_screenshot(
        make_asset(
            _uid("cam2"),
            original_file_name="IMG_1002.HEIC",
            original_mime_type="image/heic",
            exif_info={"make": None, "model": "iPhone 15 Pro"},
        )
    )
    # Camera PNG with real EXIF -> False
    assert not is_screenshot(
        make_asset(
            _uid("cam3"),
            original_file_name="export.png",
            original_mime_type="image/png",
            exif_info={"make": "Sony", "model": "A7 IV"},
        )
    )


@pytest.mark.parametrize("orientation", ["5", "6", "7", "8", 5, 6, 7, 8])
def test_effective_dimensions_swaps_for_exif_rotations_5_through_8(
    orientation: object,
) -> None:
    asset = make_asset(
        _uid(f"rot-{orientation}"),
        exif_info={
            "exifImageWidth": 4000,
            "exifImageHeight": 3000,
            "orientation": orientation,
        },
    )
    assert effective_dimensions(asset) == (3000, 4000)


def test_metadata_filters_orientation_dimensions_screenshots_and_favorites(
    tmp_path: Path,
) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")

    # 1. Good landscape photo (4000x3000, orientation 1)
    id_good = _uid("good-land")
    server.add_asset(
        make_asset(
            id_good,
            people=[ALICE_ID],
            original_file_name="E02A0500.JPG",
            exif_info={
                "make": "Canon",
                "exifImageWidth": 4000,
                "exifImageHeight": 3000,
                "orientation": "1",
            },
        ),
        thumbnail_bytes=_make_scene_a(),
    )

    # 2. Rotated portrait photo (raw 4000x3000 with EXIF orientation="6" -> effective 3000x4000 portrait!)
    id_rot_portrait = _uid("rot-port")
    server.add_asset(
        make_asset(
            id_rot_portrait,
            people=[ALICE_ID],
            original_file_name="IMG_PORT.JPG",
            exif_info={
                "model": "iPhone 15",
                "exifImageWidth": 4000,
                "exifImageHeight": 3000,
                "orientation": "6",
            },
        ),
        thumbnail_bytes=_make_scene_b(),
    )

    # 3. Low-res landscape photo (800x600 -> below min_width 1200 / min_height 800)
    id_lowres = _uid("lowres")
    server.add_asset(
        make_asset(
            id_lowres,
            people=[ALICE_ID],
            original_file_name="SMALL.JPG",
            exif_info={
                "make": "Canon",
                "exifImageWidth": 800,
                "exifImageHeight": 600,
                "orientation": "1",
            },
        ),
        thumbnail_bytes=_make_scene_c(),
    )

    # 4. Landscape screenshot PNG (2560x1440, no camera EXIF)
    id_screenshot = _uid("screenshot")
    server.add_asset(
        make_asset(
            id_screenshot,
            people=[ALICE_ID],
            original_file_name="IMG_9999.PNG",
            original_mime_type="image/png",
            exif_info={"exifImageWidth": 2560, "exifImageHeight": 1440},
        ),
        thumbnail_bytes=_make_scene_d(),
    )

    # 5. Favorite landscape photo
    id_fav = _uid("fav-land")
    server.add_asset(
        make_asset(
            id_fav,
            people=[ALICE_ID],
            is_favorite=True,
            original_file_name="FAV.JPG",
            exif_info={
                "make": "Nikon",
                "exifImageWidth": 3000,
                "exifImageHeight": 2000,
                "orientation": "1",
            },
            file_created_at="2025-06-16T12:00:00.000Z",
        ),
        thumbnail_bytes=_make_scene_b(),
    )

    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    db_path = tmp_path / "state.db"

    # Landscape + min 1200x800 + skip_screenshots=True -> keeps only id_good and id_fav!
    cfg_land = AlbumConfig(
        key="land",
        name="Landscape",
        people=("Alice",),
        curation=CurationConfig(
            curation_enabled=True,
            skip_screenshots=True,
            orientation="landscape",
            min_width=1200,
            min_height=800,
            dedup_enabled=False,
        ),
    )
    with _make_client(server) as client, Ledger(db_path) as ledger:
        res = sync_album(cfg_land, client, ledger, dry_run=True, now=run_now)
        assert res.ok
        assert res.matched_count == 5
        assert res.filtered_metadata_count == 3
        assert res.selected_count == 2
        assert {a["id"] for a in res.sample_new_assets} == {id_good, id_fav}

        # Toggle skip_screenshots=False -> screenshot now passes!
        cfg_allow_ss = AlbumConfig(
            key="land-ss",
            name="Landscape SS",
            people=("Alice",),
            curation=CurationConfig(
                curation_enabled=True,
                skip_screenshots=False,
                orientation="landscape",
                min_width=1200,
                min_height=800,
                dedup_enabled=False,
            ),
        )
        res_ss = sync_album(cfg_allow_ss, client, ledger, dry_run=True, now=run_now)
        assert res_ss.selected_count == 3
        assert id_screenshot in {a["id"] for a in res_ss.sample_new_assets}

        # Portrait filter -> picks ONLY the EXIF-rotated portrait photo!
        cfg_port = AlbumConfig(
            key="port",
            name="Portrait",
            people=("Alice",),
            curation=CurationConfig(
                curation_enabled=True,
                skip_screenshots=True,
                orientation="portrait",
                dedup_enabled=False,
            ),
        )
        res_port = sync_album(cfg_port, client, ledger, dry_run=True, now=run_now)
        assert res_port.selected_count == 1
        assert [a["id"] for a in res_port.sample_new_assets] == [id_rot_portrait]

        # favorites_only=True -> keeps ONLY id_fav!
        cfg_fav = AlbumConfig(
            key="favs",
            name="Favorites",
            people=("Alice",),
            curation=CurationConfig(
                curation_enabled=True,
                favorites_only=True,
                dedup_enabled=False,
            ),
        )
        res_fav = sync_album(cfg_fav, client, ledger, dry_run=True, now=run_now)
        assert res_fav.selected_count == 1
        assert [a["id"] for a in res_fav.sample_new_assets] == [id_fav]

        # Zero thumbnails were downloaded because dedup_enabled=False and min_quality_score=None!
        thumb_reqs = [p for m, p, _ in server.requests_log if "/thumbnail" in p]
        assert thumb_reqs == []


# ---------------------------------------------------------------------------
# 3. Greedy Medoid Clustering (No Chaining), Stacks/Duplicates, Multi-People & Daily Cap
# ---------------------------------------------------------------------------


def test_greedy_clustering_avoids_runaway_chaining() -> None:
    """A~B (dist 10), B~C (dist 10), but A!~C (dist 20) -> A (top seed) + B cluster, C stays separate!"""
    base_ts = datetime(2025, 12, 1, 18, 0, 0, tzinfo=timezone.utc)
    # Construct deterministic 64-bit hashes with exact pairwise Hamming distances:
    # hA = 0x0000000000000000
    # hB = 0x00000000000003ff (10 bits different from A)
    # hC = 0x00000000000fffff (20 bits different from A, 10 bits different from B)
    h_a = "0000000000000000"
    h_b = "00000000000003ff"
    h_c = "00000000000fffff"

    def _cand(aid: str, h: str, score: float) -> _Candidate:
        m = AssetMetrics(aid, h, h, 80.0, 128.0, 50.0, score, "2026-01-01T00:00:00Z")
        return _Candidate(
            asset_id=aid,
            asset={"id": aid, "type": "IMAGE"},
            timestamp=base_ts,
            local_day="2025-12-01",
            stack_key=None,
            dup_key=None,
            is_favorite=False,
            matched_people_count=1,
            metrics=m,
            ranking_score=score,
        )

    cands = [
        _cand("a", h_a, 90.0),
        _cand("b", h_b, 80.0),
        _cand("c", h_c, 70.0),
    ]
    winners, collapsed, _samples = _cluster_candidates(
        cands,
        burst_window_minutes=15,
        similarity_threshold=12,
        max_per_cluster=1,
        decided_ids=set(),
    )
    # Single-linkage would have chained A-B-C into 1 cluster; greedy medoid keeps A and C!
    assert {w.asset_id for w in winners} == {"a", "c"}
    assert collapsed == 1


def test_burst_clustering_stacks_duplicates_prefer_multiple_people_and_daily_cap(
    tmp_path: Path,
) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    server.add_person(BOB_ID, "Bob")

    # Burst 1 (Santa burst, 3 similar shots 10s apart):
    # - s1_blur: blurry (dropped by min_quality_score)
    # - s2_single: sharp, Alice only
    # - s3_both: slightly shifted sharp, Alice + Bob -> prefer_multiple_people makes s3_both win!
    s1_blur = _uid("santa-blur")
    s2_single = _uid("santa-single")
    s3_both = _uid("santa-both")
    server.add_asset(
        make_asset(
            s1_blur,
            people=[ALICE_ID],
            file_created_at="2025-12-01T01:26:00.000Z",
            local_date_time="2025-11-30T18:26:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_a_blurred(),
    )
    server.add_asset(
        make_asset(
            s2_single,
            people=[ALICE_ID],
            file_created_at="2025-12-01T01:26:10.000Z",
            local_date_time="2025-11-30T18:26:10.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_a(),
    )
    server.add_asset(
        make_asset(
            s3_both,
            people=[ALICE_ID, BOB_ID],
            file_created_at="2025-12-01T01:26:20.000Z",
            local_date_time="2025-11-30T18:26:20.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_a(shift_x=4, shift_y=2, bright_delta=6),
    )

    # Stacked pair (hours apart & visually distinct, but share stackId -> MUST cluster!)
    st1 = _uid("stack-1")
    st2 = _uid("stack-2")
    server.add_asset(
        make_asset(
            st1,
            people=[ALICE_ID],
            stack={"id": "stack-xyz"},
            file_created_at="2025-12-01T04:00:00.000Z",
            local_date_time="2025-11-30T21:00:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_b(),
    )
    server.add_asset(
        make_asset(
            st2,
            people=[ALICE_ID],
            stack={"id": "stack-xyz"},
            is_favorite=True,  # Favorite must win stack!
            file_created_at="2025-12-01T06:00:00.000Z",
            local_date_time="2025-11-30T23:00:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_c(),
    )

    # Duplicate pair (share duplicateId -> MUST cluster!)
    d1 = _uid("dup-1")
    d2 = _uid("dup-2")
    server.add_asset(
        make_asset(
            d1,
            people=[ALICE_ID],
            duplicate_id="dup-group-1",
            file_created_at="2025-12-01T05:00:00.000Z",
            local_date_time="2025-11-30T22:00:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_d(),
    )
    server.add_asset(
        make_asset(
            d2,
            people=[ALICE_ID],
            duplicate_id="dup-group-1",
            file_created_at="2025-12-01T05:01:00.000Z",
            local_date_time="2025-11-30T22:01:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 2000, "exifImageHeight": 1500},
        ),
        thumbnail_bytes=_make_scene_d(),
    )

    # All 7 assets share local_date_time day "2025-11-30"!
    # After filtering s1_blur (quality < 35) and clustering into 3 distinct clusters
    # (winners: s3_both, st2 [fav], d1 [higher res]), apply max_per_day=2!
    # Favorite st2 MUST survive daily cap + next highest-scoring cluster!
    cfg = AlbumConfig(
        key="curated",
        name="Curated Family",
        people=("Alice", "Bob"),
        match="any",
        curation=CurationConfig(
            curation_enabled=True,
            prioritize_favorites=True,
            prefer_multiple_people=True,
            skip_screenshots=True,
            orientation="landscape",
            min_width=1200,
            min_height=800,
            dedup_enabled=True,
            burst_window_minutes=15,
            similarity_threshold=12,
            max_per_cluster=1,
            max_per_day=2,
            min_quality_score=35.0,
        ),
    )

    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)
    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = sync_album(cfg, client, ledger, dry_run=False, now=run_now)
        assert res.ok
        assert res.matched_count == 7
        assert res.filtered_metadata_count == 0
        assert res.filtered_quality_count == 1  # s1_blur dropped
        assert res.collapsed_similar_count == 3  # s2_single, st1, d2 collapsed
        assert res.capped_daily_count == 1  # 3 clusters -> 2 for local day 2025-11-30
        assert res.selected_count == 2
        assert res.added_count == 2
        assert res.album_id is not None

        chosen = set(server.album_assets[res.album_id])
        assert st2 in chosen  # favorite always wins its stack AND daily cap
        assert s2_single not in chosen  # lost burst to s3_both (Alice+Bob)
        assert st1 not in chosen
        assert d2 not in chosen
        assert s1_blur not in chosen
        assert len(res.sample_clusters) >= 1


# ---------------------------------------------------------------------------
# 4. Already-Decided Cluster Protection + SQLite Metrics Caching + v1 Migration
# ---------------------------------------------------------------------------


def test_removing_burst_winner_does_not_backfill_runner_ups_and_caches_metrics(
    tmp_path: Path,
) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")

    # 3 similar Santa shots taken 5 seconds apart
    b1 = _uid("burst-1")
    b2 = _uid("burst-2")
    b3 = _uid("burst-3")
    for idx, (aid, img_b) in enumerate(
        [
            (b1, _make_scene_a()),
            (b2, _make_scene_a(shift_x=3, shift_y=1, bright_delta=4)),
            (b3, _make_scene_a(shift_x=-2, shift_y=2, bright_delta=-4)),
        ]
    ):
        server.add_asset(
            make_asset(
                aid,
                people=[ALICE_ID],
                file_created_at=f"2025-12-01T18:00:{idx * 5:02d}.000Z",
                exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
            ),
            thumbnail_bytes=img_b,
        )

    cfg = AlbumConfig(
        key="santa",
        name="Santa Highlights",
        people=("Alice",),
        curation=CurationConfig(
            curation_enabled=True,
            dedup_enabled=True,
            burst_window_minutes=15,
            similarity_threshold=12,
            max_per_cluster=1,
            min_quality_score=35.0,
        ),
    )

    db_path = tmp_path / "state.db"
    run_now = datetime(2026, 6, 1, tzinfo=timezone.utc)

    with _make_client(server) as client, Ledger(db_path) as ledger:
        # First sync fetches 3 thumbnails, caches them, picks 1 winner.
        res1 = sync_album(cfg, client, ledger, dry_run=False, now=run_now)
        assert res1.ok
        assert res1.selected_count == 1
        assert res1.collapsed_similar_count == 2
        assert res1.added_count == 1
        assert res1.album_id is not None
        winner_id = server.album_assets[res1.album_id][0]
        assert ledger.get_asset_metrics_count() == 3

        thumb_reqs_after_1 = sum(
            1 for _, p, _ in server.requests_log if "/thumbnail" in p
        )
        assert thumb_reqs_after_1 == 3

        # User manually removes the chosen burst winner from the Immich album!
        server.remove_asset_from_album(res1.album_id, winner_id)
        assert server.album_assets[res1.album_id] == []

        # Even if a brand-new, slightly higher-scoring favorite shot is added to the exact same burst?
        # Wait: normal case — next sync must NOT re-add winner_id AND must NOT backfill b2/b3!
        res2 = sync_album(cfg, client, ledger, dry_run=False, now=run_now)
        assert res2.ok
        assert res2.added_count == 0
        assert res2.skipped_ledger_count == 1
        assert server.album_assets[res1.album_id] == []

        # Also test: even if a runner-up is later favorited (raising its score above winner_id),
        # already-decided cluster protection keeps the cluster closed so runner-ups don't flood in!
        other_id = b2 if winner_id != b2 else b3
        server.assets[other_id]["isFavorite"] = True
        res3 = sync_album(cfg, client, ledger, dry_run=False, now=run_now)
        assert res3.ok
        assert res3.added_count == 0
        assert res3.skipped_ledger_count == 1
        assert server.album_assets[res1.album_id] == []

        # Second & third runs downloaded ZERO thumbnails because all 3 were cached in SQLite!
        thumb_reqs_after_3 = sum(
            1 for _, p, _ in server.requests_log if "/thumbnail" in p
        )
        assert thumb_reqs_after_3 == 3


def test_sqlite_v1_schema_migration_preserves_existing_albums(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v1.db"
    conn = sqlite3.connect(str(db_path))
    with conn:
        conn.executescript(
            """
            CREATE TABLE added_assets (
                album_key TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                album_id TEXT,
                first_seen_at TEXT NOT NULL,
                source TEXT NOT NULL,
                PRIMARY KEY (album_key, asset_id)
            );
            CREATE TABLE sync_runs (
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
            CREATE TABLE smart_albums (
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
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO smart_albums (
                key, name, album_id, enabled, create_if_missing,
                people_json, match_mode, media_type,
                include_archived, include_hidden, max_age_years,
                created_at, updated_at
            ) VALUES (
                'legacy-album', 'Legacy Album', 'alb-old', 1, 1,
                '["Alice"]', 'any', 'image', 0, 0, 10.0,
                '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z'
            );
            """
        )
    conn.close()

    # Opening with Ledger migrates cleanly with curation_enabled=False on legacy row.
    with Ledger(db_path) as ledger:
        rec = ledger.get_smart_album("legacy-album")
        assert rec is not None
        assert rec.name == "Legacy Album"
        assert rec.curation.curation_enabled is False
        assert rec.curation.orientation == "any"
        assert rec.curation.burst_window_minutes == 15
        assert rec.curation.similarity_threshold == 12
        assert rec.curation.max_per_cluster == 1
        assert rec.curation.min_width is None
        assert ledger.get_asset_metrics_count() == 0

        # Updating curation on the migrated row persists cleanly.
        updated = ledger.update_smart_album("legacy-album", **SCREENSAVER_PRESET)
        assert updated.curation.curation_enabled is True
        assert updated.curation.orientation == "landscape"
        assert updated.curation.min_width == 1200
        assert updated.curation.max_per_day == 4
        assert updated.curation.min_quality_score == 35.0


# ---------------------------------------------------------------------------
# 5. YAML Curation Parsing
# ---------------------------------------------------------------------------


def test_yaml_supports_flat_and_nested_curation_config(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
immich:
  url: https://photos.example.com
albums:
  - key: flat-curated
    name: Flat Curated
    people: [Alice]
    curation_enabled: true
    orientation: landscape
    min_width: 1200
    min_height: 800
    similarity_threshold: 18
    max_per_day: 4
    min_quality_score: 35
  - key: nested-curated
    name: Nested Curated
    people: [Bob]
    curation:
      enabled: true
      favorites_only: true
      burst_window_minutes: 30
      max_per_cluster: 2
""",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    a0, a1 = cfg.albums
    assert a0.curation.curation_enabled is True
    assert a0.curation.orientation == "landscape"
    assert a0.curation.min_width == 1200
    assert a0.curation.similarity_threshold == 18
    assert a0.curation.max_per_day == 4
    assert a0.curation.min_quality_score == 35.0

    assert a1.curation.curation_enabled is True
    assert a1.curation.favorites_only is True
    assert a1.curation.burst_window_minutes == 30
    assert a1.curation.max_per_cluster == 2

    # Invalid similarity_threshold > 64 raises ConfigError
    bad_file = tmp_path / "bad.yaml"
    bad_file.write_text(
        """
immich:
  url: https://photos.example.com
albums:
  - name: Bad
    people: [Alice]
    similarity_threshold: 99
""",
        encoding="utf-8",
    )
    with pytest.raises(ConfigError, match="similarity_threshold"):
        load_config(bad_file)


# ---------------------------------------------------------------------------
# 6. Async Jobs API, Cached Previews & Safe Rebuild Flow
# ---------------------------------------------------------------------------


def test_web_async_preview_caches_metrics_and_rebuild_unlinks_album_only(
    tmp_path: Path,
) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")

    # Populate an existing album with 3 assets:
    # - a_good: sharp landscape photo
    # - a_dup: near-duplicate burst shot of a_good (should be collapsed on curated rebuild!)
    # - a_screenshot: PNG screenshot (should be dropped on curated rebuild!)
    a_good = _uid("reb-good")
    a_dup = _uid("reb-dup")
    a_ss = _uid("reb-ss")
    a_other_album_asset = _uid("other-album-asset")

    server.add_asset(
        make_asset(
            a_good,
            people=[ALICE_ID],
            file_created_at="2025-12-01T18:00:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_a(),
    )
    server.add_asset(
        make_asset(
            a_dup,
            people=[ALICE_ID],
            file_created_at="2025-12-01T18:00:10.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_a(shift_x=3, shift_y=1, bright_delta=5),
    )
    server.add_asset(
        make_asset(
            a_ss,
            people=[ALICE_ID],
            original_file_name="Screenshot 2025-12-01.png",
            original_mime_type="image/png",
            file_created_at="2025-12-01T19:00:00.000Z",
            exif_info={"exifImageWidth": 2560, "exifImageHeight": 1440},
        ),
        thumbnail_bytes=_make_scene_b(),
    )
    server.add_asset(
        make_asset(a_other_album_asset, people=[ALICE_ID]),
        thumbnail_bytes=_make_scene_c(),
    )

    album_id = _uid("immich-album-family")
    server.add_album(album_id, "Family Highlights", asset_ids=[a_good, a_dup, a_ss])

    client, state_path = _make_web_client(tmp_path, server)

    with client:
        # 1. Create smart album with Screensaver Preset curation enabled
        create_payload = {
            "name": "Family Highlights",
            "album_id": album_id,
            "people": [ALICE_ID],
            **SCREENSAVER_PRESET,
        }
        cr = client.post("/api/albums", json=create_payload)
        assert cr.status_code == 201
        album = cr.json()["album"]
        key = album["key"]
        assert album["curation_enabled"] is True
        assert album["orientation"] == "landscape"
        assert album["min_quality_score"] == 35.0

        # Seed a separate album's ledger to confirm rebuild only resets the target album's ledger.
        with Ledger(state_path) as ledger:
            ledger.record_assets(
                "other-album", [a_other_album_asset], album_id="other-id", source="synced"
            )
            ledger.record_assets(
                key, [a_good, a_dup, a_ss], album_id=album_id, source="existing"
            )

        # 2. Async unsaved preview -> polls to completion, caches metrics, zero Immich mutations!
        p1 = client.post("/api/albums/preview?async=1", json=create_payload)
        assert p1.status_code == 202
        job1 = _poll_until_done(client, p1.json()["job_id"])
        assert job1["status"] == "completed"
        prev_res = job1["result"]["preview"]
        assert prev_res["curation_enabled"] is True
        assert prev_res["matched_count"] == 4
        assert prev_res["filtered_metadata_count"] == 2  # a_ss + a_other_album_asset (no dims)
        assert prev_res["collapsed_similar_count"] == 1  # a_dup collapsed into a_good
        assert prev_res["selected_count"] == 1
        assert len(prev_res["sample_clusters"]) == 1
        assert server.mutating_requests() == []

        thumb_count_after_p1 = sum(
            1 for _, p, _ in server.requests_log if "/thumbnail" in p
        )
        assert thumb_count_after_p1 == 2  # only a_good and a_dup (screenshot skipped BEFORE download!)

        # 3. Second async dry-run preview reuses SQLite asset_metrics cache -> ZERO new thumbnail downloads!
        p2 = client.post(f"/api/albums/{key}/dry-run?async=1")
        assert p2.status_code == 202
        job2 = _poll_until_done(client, p2.json()["job_id"])
        assert job2["status"] == "completed"
        thumb_count_after_p2 = sum(
            1 for _, p, _ in server.requests_log if "/thumbnail" in p
        )
        assert thumb_count_after_p2 == thumb_count_after_p1

        # /api/status exposes metrics_cached_count and screensaver_preset
        st = client.get("/api/status").json()
        assert st["metrics_cached_count"] == 2
        assert st["screensaver_preset"]["orientation"] == "landscape"

        # 4. Rebuild requires {"confirm": true}
        bad_reb = client.post(f"/api/albums/{key}/rebuild", json={"confirm": False})
        assert bad_reb.status_code == 400

        # 5. Confirmed rebuild unlinks old entries via DELETE /api/albums/{id}/assets ONLY,
        # resets ledger for this album only, and adds ONLY the 1 curated winner!
        reb = client.post(f"/api/albums/{key}/rebuild", json={"confirm": True})
        assert reb.status_code == 202
        reb_job = _poll_until_done(client, reb.json()["job_id"])
        assert reb_job["status"] == "completed"
        reb_data = reb_job["result"]
        assert reb_data["removed_from_album_count"] == 3
        assert reb_data["cleared_ledger_count"] == 3
        assert reb_data["result"]["added_count"] == 1
        assert server.album_assets[album_id] == [a_good]

        # CRITICAL SAFETY CHECK: ONLY DELETE /api/albums/{id}/assets was called, NEVER DELETE /api/assets!
        delete_reqs = [
            (m, p, b) for m, p, b in server.requests_log if m == "DELETE"
        ]
        assert len(delete_reqs) == 1
        assert delete_reqs[0][1] == f"/api/albums/{album_id}/assets"
        assert set(delete_reqs[0][2]["ids"]) == {a_good, a_dup, a_ss}
        assert all(p != "/api/assets" for _, p, _ in delete_reqs)
        # All original library assets still exist untouched in FakeImmichServer!
        assert {a_good, a_dup, a_ss, a_other_album_asset}.issubset(server.assets.keys())

        # Ledger for other-album was untouched; metrics cache still intact!
        with Ledger(state_path) as ledger:
            assert ledger.get_recorded_asset_ids("other-album") == {a_other_album_asset}
            assert ledger.get_recorded_asset_ids(key) == {a_good}
            assert ledger.get_asset_metrics_count() == 2

        # Unknown job ID -> 404
        assert client.get("/api/jobs/nonexistent-job").status_code == 404


def test_rebuild_batches_removals_in_chunks_of_500(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")
    album_id = _uid("big-rebuild-album")
    existing_ids = [_uid(f"old-{i}") for i in range(620)]
    for aid in existing_ids:
        server.add_asset(make_asset(aid, people=[]))
    server.add_album(album_id, "Big Rebuild", asset_ids=existing_ids)

    cfg = AlbumConfig(
        key="big-rebuild",
        name="Big Rebuild",
        album_id=album_id,
        people=("Alice",),
    )

    with _make_client(server) as client, Ledger(tmp_path / "state.db") as ledger:
        res = rebuild_album(cfg, client, ledger, batch_size=500)
        assert res.ok
        assert res.removed_from_album_count == 620
        assert server.album_assets[album_id] == []

    del_sizes = [
        len(b["ids"])
        for m, p, b in server.requests_log
        if m == "DELETE" and p == f"/api/albums/{album_id}/assets" and b
    ]
    assert del_sizes == [500, 120]


def test_async_sync_sync_all_and_favorite_bypasses_min_quality(tmp_path: Path) -> None:
    server = FakeImmichServer()
    server.add_person(ALICE_ID, "Alice")

    # Blurry photo marked as favorite -> kept when prioritize_favorites=True!
    fav_blur = _uid("fav-blur")
    plain_blur = _uid("plain-blur")
    server.add_asset(
        make_asset(
            fav_blur,
            people=[ALICE_ID],
            is_favorite=True,
            file_created_at="2025-10-01T12:00:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_a_blurred(),
    )
    server.add_asset(
        make_asset(
            plain_blur,
            people=[ALICE_ID],
            is_favorite=False,
            file_created_at="2025-10-02T12:00:00.000Z",
            exif_info={"make": "Canon", "exifImageWidth": 4000, "exifImageHeight": 3000},
        ),
        thumbnail_bytes=_make_scene_a_blurred(),
    )

    client, _ = _make_web_client(tmp_path, server)
    with client:
        cr = client.post(
            "/api/albums",
            json={
                "name": "Fav Bypass",
                "people": [ALICE_ID],
                "curation_enabled": True,
                "prioritize_favorites": True,
                "min_quality_score": 40,
                "dedup_enabled": False,
            },
        )
        assert cr.status_code == 201
        key = cr.json()["album"]["key"]

        # Async single-album sync
        s = client.post(f"/api/albums/{key}/sync?async=1")
        assert s.status_code == 202
        s_job = _poll_until_done(client, s.json()["job_id"])
        assert s_job["status"] == "completed"
        res = s_job["result"]["result"]
        assert res["filtered_quality_count"] == 1
        assert res["added_count"] == 1
        assert server.album_assets[res["album_id"]] == [fav_blur]

        # Async sync-all
        sa = client.post("/api/sync-all?async=1")
        assert sa.status_code == 202
        sa_job = _poll_until_done(client, sa.json()["job_id"])
        assert sa_job["status"] == "completed"
        assert sa_job["result"]["succeeded"] == 1
        assert sa_job["result"]["total_albums"] == 1

