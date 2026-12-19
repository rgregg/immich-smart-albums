"""100% local photo curation, metadata filtering, burst clustering, and daily caps."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Sequence

from .config import CurationConfig
from .immich import ImmichClient
from .ledger import Ledger
from .quality import AssetMetrics, ensure_asset_metrics, perceptual_distance

# Progress callback: (phase, processed, total, cached, message)
ProgressCallback = Callable[[str, int, int, int, str], None]

_SCREENSHOT_NAME_RE = re.compile(
    r"(^|[\s._/-])(screen[\s_-]?shot|bildschirmfoto|captura|capture[\s_-]?d|rp[\s_-]?replay|snipping)",
    re.IGNORECASE,
)
_SWAP_ORIENTATION_NUMS = frozenset({5, 6, 7, 8})
_SWAP_ORIENTATION_TEXT = frozenset(
    {
        "rotate 90 cw",
        "rotate 270 cw",
        "rotate 90 ccw",
        "mirror horizontal and rotate 90 cw",
        "mirror horizontal and rotate 270 cw",
    }
)


@dataclass
class _Candidate:
    asset_id: str
    asset: dict[str, Any]
    timestamp: datetime | None
    local_day: str
    stack_key: str | None
    dup_key: str | None
    is_favorite: bool
    matched_people_count: int
    metrics: AssetMetrics | None
    ranking_score: float


@dataclass
class CurationOutcome:
    selected_assets: dict[str, dict[str, Any]]
    metrics_by_id: dict[str, AssetMetrics] = field(default_factory=dict)
    scores_by_id: dict[str, float] = field(default_factory=dict)
    filtered_metadata_count: int = 0
    filtered_quality_count: int = 0
    collapsed_similar_count: int = 0
    capped_daily_count: int = 0
    sample_clusters: list[dict[str, Any]] = field(default_factory=list)


def _parse_datetime(asset: Mapping[str, Any]) -> datetime | None:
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


def _format_utc(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{utc_dt.microsecond // 1000:03d}Z"


def _orientation_swaps_axes(raw_orientation: Any) -> bool:
    if raw_orientation is None:
        return False
    if isinstance(raw_orientation, int):
        return raw_orientation in _SWAP_ORIENTATION_NUMS
    if isinstance(raw_orientation, str):
        cleaned = raw_orientation.strip()
        if cleaned.isdigit():
            return int(cleaned) in _SWAP_ORIENTATION_NUMS
        return cleaned.lower() in _SWAP_ORIENTATION_TEXT
    return False


def effective_dimensions(asset: Mapping[str, Any]) -> tuple[int | None, int | None]:
    """Compute effective (width, height) accounting for EXIF orientation 5/6/7/8."""
    exif = asset.get("exifInfo")
    if isinstance(exif, Mapping):
        ew = exif.get("exifImageWidth")
        eh = exif.get("exifImageHeight")
        if isinstance(ew, (int, float)) and isinstance(eh, (int, float)) and ew > 0 and eh > 0:
            w, h = int(ew), int(eh)
            if _orientation_swaps_axes(exif.get("orientation")):
                return h, w
            return w, h

    top_w = asset.get("width")
    top_h = asset.get("height")
    if (
        isinstance(top_w, (int, float))
        and isinstance(top_h, (int, float))
        and top_w > 0
        and top_h > 0
    ):
        w, h = int(top_w), int(top_h)
        # If exifInfo didn't provide raw dims but did provide orientation, honor it only
        # when top-level dims are not already oriented (rare edge case if exif dims missing).
        return w, h

    return None, None


def is_screenshot(asset: Mapping[str, Any]) -> bool:
    """Detect screenshots and non-camera PNG/GIF graphics without dropping camera photos."""
    fname = str(asset.get("originalFileName") or "").strip()
    fname_lower = fname.lower()
    mime = str(asset.get("originalMimeType") or "").strip().lower()

    # Explicit screenshot filename patterns always identify screenshots.
    if fname and _SCREENSHOT_NAME_RE.search(fname):
        return True

    exif = asset.get("exifInfo")
    has_camera_exif = False
    if isinstance(exif, Mapping):
        make = str(exif.get("make") or "").strip()
        model = str(exif.get("model") or "").strip()
        lens = str(exif.get("lensModel") or "").strip()
        fnum = exif.get("fNumber")
        exp = str(exif.get("exposureTime") or "").strip()
        iso = exif.get("iso")
        has_camera_exif = bool(
            make
            or model
            or lens
            or exp
            or (isinstance(fnum, (int, float)) and fnum > 0)
            or (isinstance(iso, (int, float)) and iso > 0)
        )

    if has_camera_exif:
        return False

    # Missing camera EXIF AND PNG/GIF/BMP format -> screenshot / graphic download.
    if mime in ("image/png", "image/gif", "image/bmp"):
        return True
    if fname_lower.endswith((".png", ".gif", ".bmp")):
        return True

    return False


def local_calendar_day(asset: Mapping[str, Any]) -> str:
    """Extract local calendar day YYYY-MM-DD (preferring Immich's localDateTime)."""
    for candidate in (
        asset.get("localDateTime"),
        (asset.get("exifInfo") or {}).get("dateTimeOriginal")
        if isinstance(asset.get("exifInfo"), Mapping)
        else None,
        asset.get("fileCreatedAt"),
        asset.get("createdAt"),
    ):
        if isinstance(candidate, str) and len(candidate.strip()) >= 10:
            day_part = candidate.strip()[:10]
            if len(day_part) == 10 and day_part[4] == "-" and day_part[7] == "-":
                return day_part
    return "unknown"


def extract_group_keys(asset: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Extract Immich stack ID and duplicate ID if present on the asset."""
    stack_key: str | None = None
    raw_stack = asset.get("stack")
    if isinstance(raw_stack, Mapping):
        sid = raw_stack.get("id") or raw_stack.get("primaryAssetId")
        if sid:
            stack_key = str(sid)
    elif isinstance(raw_stack, str) and raw_stack.strip():
        stack_key = raw_stack.strip()
    if stack_key is None:
        raw_sid = asset.get("stackId")
        if isinstance(raw_sid, str) and raw_sid.strip():
            stack_key = raw_sid.strip()

    dup_key: str | None = None
    raw_dup = asset.get("duplicateId")
    if isinstance(raw_dup, str) and raw_dup.strip():
        dup_key = raw_dup.strip()

    return stack_key, dup_key


def passes_metadata_filters(
    asset: Mapping[str, Any], curation: CurationConfig
) -> bool:
    """Apply cheap metadata-only screensaver filters before downloading any thumbnails."""
    if curation.favorites_only and not bool(asset.get("isFavorite")):
        return False

    if curation.skip_screenshots and is_screenshot(asset):
        return False

    w, h = effective_dimensions(asset)
    if curation.orientation == "landscape":
        if w is None or h is None or w <= h:
            return False
    elif curation.orientation == "portrait":
        if w is None or h is None or h <= w:
            return False

    if curation.min_width is not None:
        if w is None or w < curation.min_width:
            return False

    if curation.min_height is not None:
        if h is None or h < curation.min_height:
            return False

    return True


def count_matched_selected_people(
    asset: Mapping[str, Any],
    target_person_ids: set[str],
    queried_person_ids: set[str] | None = None,
) -> int:
    """Count how many of the album's configured people appear in this asset."""
    matched: set[str] = set()
    target_lower = {pid.lower() for pid in target_person_ids}
    if queried_person_ids:
        for pid in queried_person_ids:
            if pid.lower() in target_lower:
                matched.add(pid.lower())

    raw_people = asset.get("people")
    if isinstance(raw_people, list):
        for person in raw_people:
            if isinstance(person, Mapping) and person.get("id"):
                pid_low = str(person["id"]).lower()
                if pid_low in target_lower:
                    matched.add(pid_low)
    return len(matched)


def compute_ranking_score(
    asset: Mapping[str, Any],
    metrics: AssetMetrics | None,
    curation: CurationConfig,
    matched_people_count: int,
) -> float:
    """Compute composite selection score used to pick burst winners and daily top shots."""
    score = metrics.quality_score if metrics is not None else 50.0

    if curation.prioritize_favorites and bool(asset.get("isFavorite")):
        score += 35.0

    if curation.prefer_multiple_people and matched_people_count >= 2:
        score += 12.0 + min(8.0, float(matched_people_count - 2) * 4.0)

    w, h = effective_dimensions(asset)
    if w is not None and h is not None:
        megapixels = (w * h) / 1_000_000.0
        score += min(5.0, megapixels / 4.0)

    exif = asset.get("exifInfo")
    if isinstance(exif, Mapping):
        rating = exif.get("rating")
        if isinstance(rating, (int, float)) and 1 <= rating <= 5:
            score += float(rating) * 2.0

    return round(score, 3)


def _asset_summary(
    cand: _Candidate, *, distance_to_seed: int | None = None
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": cand.asset_id,
        "date": _format_utc(cand.timestamp) if cand.timestamp is not None else None,
        "type": str(cand.asset.get("type") or "IMAGE"),
        "thumbnailUrl": f"/api/immich/assets/{cand.asset_id}/thumbnail",
        "quality_score": (
            round(cand.metrics.quality_score, 1) if cand.metrics is not None else None
        ),
        "is_favorite": cand.is_favorite,
    }
    if distance_to_seed is not None:
        out["distance"] = distance_to_seed
    return out


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _cluster_candidates(
    candidates: Sequence[_Candidate],
    *,
    burst_window_minutes: int,
    similarity_threshold: int,
    max_per_cluster: int,
    decided_ids: set[str],
) -> tuple[list[_Candidate], int, list[dict[str, Any]]]:
    """Group burst/stacked/duplicate candidates and pick up to max_per_cluster winners.

    Uses greedy medoid clustering (highest-scoring candidate seeds each cluster) so
    runaway single-linkage chaining cannot collapse unrelated photos. If a cluster
    already contains decided asset(s) (in the album or previously removed in the
    ledger), those decided slots are respected so runner-ups do not backfill!
    """
    n = len(candidates)
    if n <= 1:
        return list(candidates), 0, []

    uf = _UnionFind(n)

    # 1. Always merge assets sharing an Immich stackId or duplicateId.
    by_stack: dict[str, int] = {}
    by_dup: dict[str, int] = {}
    for idx, cand in enumerate(candidates):
        if cand.stack_key:
            prev = by_stack.get(cand.stack_key)
            if prev is not None:
                uf.union(prev, idx)
            else:
                by_stack[cand.stack_key] = idx
        if cand.dup_key:
            prev = by_dup.get(cand.dup_key)
            if prev is not None:
                uf.union(prev, idx)
            else:
                by_dup[cand.dup_key] = idx

    # 2. Merge consecutive dated assets within burst_window_minutes.
    window = timedelta(minutes=burst_window_minutes)
    dated_indices = [i for i, c in enumerate(candidates) if c.timestamp is not None]
    dated_indices.sort(
        key=lambda i: (candidates[i].timestamp, candidates[i].asset_id)  # type: ignore[arg-type]
    )
    for pos in range(1, len(dated_indices)):
        prev_i = dated_indices[pos - 1]
        curr_i = dated_indices[pos]
        prev_dt = candidates[prev_i].timestamp
        curr_dt = candidates[curr_i].timestamp
        assert prev_dt is not None and curr_dt is not None
        if (curr_dt - prev_dt) <= window:
            uf.union(prev_i, curr_i)

    # Collect buckets.
    buckets: dict[int, list[_Candidate]] = {}
    for idx, cand in enumerate(candidates):
        root = uf.find(idx)
        buckets.setdefault(root, []).append(cand)

    winners: list[_Candidate] = []
    collapsed_count = 0
    cluster_records: list[tuple[int, float, set[str], dict[str, Any]]] = []

    def _cand_rank_key(c: _Candidate) -> tuple[float, float, str]:
        q = c.metrics.quality_score if c.metrics is not None else 50.0
        return (-c.ranking_score, -q, c.asset_id)

    for bucket in buckets.values():
        if len(bucket) == 1:
            winners.append(bucket[0])
            continue

        # Sort descending by ranking score so the best photo seeds each cluster.
        ordered = sorted(bucket, key=_cand_rank_key)

        clusters: list[dict[str, Any]] = []
        for cand in ordered:
            best_cluster: dict[str, Any] | None = None
            best_dist = 10_000

            for cl in clusters:
                forced = (
                    (cand.stack_key is not None and cand.stack_key in cl["stacks"])
                    or (cand.dup_key is not None and cand.dup_key in cl["dups"])
                )
                if forced:
                    dist = (
                        perceptual_distance(cand.metrics, cl["seed"].metrics)
                        if cand.metrics is not None and cl["seed"].metrics is not None
                        else 0
                    )
                    best_cluster = cl
                    best_dist = dist
                    break

                if cand.metrics is not None and cl["seed"].metrics is not None:
                    dist = perceptual_distance(cand.metrics, cl["seed"].metrics)
                    if dist <= similarity_threshold and dist < best_dist:
                        best_cluster = cl
                        best_dist = dist

            if best_cluster is not None:
                best_cluster["members"].append((cand, best_dist))
                if cand.stack_key:
                    best_cluster["stacks"].add(cand.stack_key)
                if cand.dup_key:
                    best_cluster["dups"].add(cand.dup_key)
            else:
                new_cl: dict[str, Any] = {
                    "seed": cand,
                    "members": [(cand, 0)],
                    "stacks": {cand.stack_key} if cand.stack_key else set(),
                    "dups": {cand.dup_key} if cand.dup_key else set(),
                }
                clusters.append(new_cl)

        for cl in clusters:
            members_with_dist: list[tuple[_Candidate, int]] = cl["members"]
            if len(members_with_dist) == 1:
                winners.append(members_with_dist[0][0])
                continue

            # Already-decided cluster protection:
            # If any member(s) of this cluster were already added to the album or
            # previously removed (present in decided_ids), reserve slots for them
            # first so runner-ups from the same burst do not flood in later!
            decided_members = [
                (c, d) for c, d in members_with_dist if c.asset_id in decided_ids
            ]
            undecided_members = [
                (c, d) for c, d in members_with_dist if c.asset_id not in decided_ids
            ]

            chosen_pairs = decided_members[:max_per_cluster]
            remaining_slots = max_per_cluster - len(chosen_pairs)
            if remaining_slots > 0:
                chosen_pairs.extend(undecided_members[:remaining_slots])

            chosen_ids = {c.asset_id for c, _ in chosen_pairs}
            dropped_pairs = [
                (c, d) for c, d in members_with_dist if c.asset_id not in chosen_ids
            ]

            winners.extend(c for c, _ in chosen_pairs)
            collapsed_count += len(dropped_pairs)

            if dropped_pairs:
                seed_cand: _Candidate = cl["seed"]
                sample_entry = {
                    "cluster_size": len(members_with_dist),
                    "date": (
                        _format_utc(seed_cand.timestamp)
                        if seed_cand.timestamp is not None
                        else None
                    ),
                    "kept": [_asset_summary(c) for c, _ in chosen_pairs],
                    "skipped": [
                        _asset_summary(c, distance_to_seed=d)
                        for c, d in dropped_pairs[:4]
                    ],
                }
                cluster_records.append(
                    (
                        len(members_with_dist),
                        seed_cand.ranking_score,
                        chosen_ids,
                        sample_entry,
                    )
                )

    cluster_records.sort(key=lambda r: (-r[0], -r[1]))
    sample_clusters = [r[3] for r in cluster_records[:12]]
    return winners, collapsed_count, sample_clusters


def curate_assets(
    matched_by_id: Mapping[str, dict[str, Any]],
    curation: CurationConfig,
    client: ImmichClient,
    ledger: Ledger,
    *,
    target_person_ids: set[str],
    matched_people_by_asset: Mapping[str, set[str]] | None = None,
    decided_ids: set[str] | None = None,
    progress_cb: ProgressCallback | None = None,
    max_workers: int = 8,
) -> CurationOutcome:
    """Run the full local curation pipeline on matched Immich assets."""
    if not curation.curation_enabled or not matched_by_id:
        return CurationOutcome(selected_assets=dict(matched_by_id))

    decided = decided_ids or set()
    total_matched = len(matched_by_id)

    # 1. Cheap metadata-only filters BEFORE any thumbnail downloads.
    if progress_cb is not None:
        progress_cb(
            "filtering",
            0,
            total_matched,
            0,
            f"Applying metadata filters to {total_matched:,} matched photo(s)...",
        )

    meta_survivors: list[dict[str, Any]] = []
    for asset in matched_by_id.values():
        if passes_metadata_filters(asset, curation):
            meta_survivors.append(asset)
    filtered_metadata_count = total_matched - len(meta_survivors)

    if not meta_survivors:
        return CurationOutcome(
            selected_assets={},
            filtered_metadata_count=filtered_metadata_count,
        )

    # 2. Fetch & cache local thumbnail visual metrics only when needed.
    metrics_by_id: dict[str, AssetMetrics] = {}
    if curation.needs_visual_analysis:
        survivor_ids = [str(a["id"]) for a in meta_survivors]

        def _on_metrics_progress(processed: int, total: int, cached: int) -> None:
            if progress_cb is not None:
                progress_cb(
                    "analyzing",
                    processed,
                    total,
                    cached,
                    f"Analyzing thumbnails: {processed:,} / {total:,} (cached: {cached:,})",
                )

        metrics_by_id = ensure_asset_metrics(
            survivor_ids,
            client,
            ledger,
            max_workers=max_workers,
            progress_cb=_on_metrics_progress,
        )

    # 3. Score survivors & apply min_quality_score filter.
    candidates: list[_Candidate] = []
    filtered_quality_count = 0

    for asset in meta_survivors:
        aid = str(asset["id"])
        metrics = metrics_by_id.get(aid)
        is_fav = bool(asset.get("isFavorite"))

        if (
            curation.min_quality_score is not None
            and metrics is not None
            and metrics.quality_score < curation.min_quality_score
            and not (curation.prioritize_favorites and is_fav)
        ):
            filtered_quality_count += 1
            continue

        queried_set = (
            matched_people_by_asset.get(aid) if matched_people_by_asset else None
        )
        people_count = count_matched_selected_people(
            asset, target_person_ids, queried_set
        )
        ranking_score = compute_ranking_score(asset, metrics, curation, people_count)
        stack_key, dup_key = extract_group_keys(asset)

        candidates.append(
            _Candidate(
                asset_id=aid,
                asset=asset,
                timestamp=_parse_datetime(asset),
                local_day=local_calendar_day(asset),
                stack_key=stack_key,
                dup_key=dup_key,
                is_favorite=is_fav,
                matched_people_count=people_count,
                metrics=metrics,
                ranking_score=ranking_score,
            )
        )

    # 4. Burst & visual similarity deduplication.
    collapsed_similar_count = 0
    sample_clusters: list[dict[str, Any]] = []
    if curation.dedup_enabled and len(candidates) > 1:
        if progress_cb is not None:
            progress_cb(
                "clustering",
                0,
                len(candidates),
                len(metrics_by_id),
                f"Clustering similar bursts across {len(candidates):,} photo(s)...",
            )
        candidates, collapsed_similar_count, sample_clusters = _cluster_candidates(
            candidates,
            burst_window_minutes=curation.burst_window_minutes,
            similarity_threshold=curation.similarity_threshold,
            max_per_cluster=curation.max_per_cluster,
            decided_ids=decided,
        )

    # 5. Per-day cap (max_per_day), keeping top distinct clusters per local calendar day.
    capped_daily_count = 0
    if curation.max_per_day is not None and candidates:
        by_day: dict[str, list[_Candidate]] = {}
        for cand in candidates:
            by_day.setdefault(cand.local_day, []).append(cand)

        capped_winners: list[_Candidate] = []
        for day_items in by_day.values():
            if len(day_items) <= curation.max_per_day:
                capped_winners.extend(day_items)
                continue
            day_items.sort(
                key=lambda c: (
                    -(1 if (curation.prioritize_favorites and c.is_favorite) else 0),
                    -c.ranking_score,
                    -(c.metrics.quality_score if c.metrics is not None else 50.0),
                    c.asset_id,
                )
            )
            capped_winners.extend(day_items[: curation.max_per_day])
            capped_daily_count += len(day_items) - curation.max_per_day
        candidates = capped_winners

    selected_assets = {c.asset_id: c.asset for c in candidates}
    scores_by_id = {c.asset_id: c.ranking_score for c in candidates}

    # Prefer up to 4 sample clusters whose kept winner survived the final selection.
    if sample_clusters:
        kept_first = [
            cl
            for cl in sample_clusters
            if any(item["id"] in selected_assets for item in cl.get("kept", []))
        ]
        other = [cl for cl in sample_clusters if cl not in kept_first]
        sample_clusters = (kept_first + other)[:4]

    return CurationOutcome(
        selected_assets=selected_assets,
        metrics_by_id=metrics_by_id,
        scores_by_id=scores_by_id,
        filtered_metadata_count=filtered_metadata_count,
        filtered_quality_count=filtered_quality_count,
        collapsed_similar_count=collapsed_similar_count,
        capped_daily_count=capped_daily_count,
        sample_clusters=sample_clusters,
    )
