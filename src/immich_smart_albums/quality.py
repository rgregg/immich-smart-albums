"""100% local perceptual hashing and image quality scoring using Pillow."""

from __future__ import annotations

import io
import logging
import math
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from statistics import median
from typing import Any, Callable, Mapping, Sequence

from PIL import Image, ImageFilter, ImageOps, ImageStat, UnidentifiedImageError

from .immich import ImmichAPIError, ImmichClient
from .ledger import Ledger, utc_now_iso

logger = logging.getLogger(__name__)

# Precomputed 8x32 cosine basis for fast 2D DCT-II pHash (top-left 8x8 frequencies).
_DCT_SIZE = 32
_DCT_LOW = 8
_DCT_COS: tuple[tuple[float, ...], ...] = tuple(
    tuple(
        math.cos(((2 * x + 1) * u * math.pi) / (2.0 * _DCT_SIZE))
        for x in range(_DCT_SIZE)
    )
    for u in range(_DCT_LOW)
)

# 3x3 discrete Laplacian kernel scaled to avoid clipping while keeping crisp sensitivity.
_LAPLACIAN_KERNEL = ImageFilter.Kernel(
    size=(3, 3),
    kernel=(0, -1, 0, -1, 4, -1, 0, -1, 0),
    scale=4,
    offset=128,
)

# Thumbnail progress callback signature: (processed, total, cached)
MetricsProgressCallback = Callable[[int, int, int], None]


@dataclass(frozen=True)
class AssetMetrics:
    """Cached local perceptual fingerprints and visual quality scores for one asset."""

    asset_id: str
    dhash: str
    phash: str
    sharpness: float
    brightness: float
    contrast: float
    quality_score: float
    computed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "asset_id": self.asset_id,
            "dhash": self.dhash,
            "phash": self.phash,
            "sharpness": self.sharpness,
            "brightness": self.brightness,
            "contrast": self.contrast,
            "quality_score": self.quality_score,
            "computed_at": self.computed_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AssetMetrics:
        return cls(
            asset_id=str(data["asset_id"]),
            dhash=str(data["dhash"]),
            phash=str(data["phash"]),
            sharpness=float(data["sharpness"]),
            brightness=float(data["brightness"]),
            contrast=float(data["contrast"]),
            quality_score=float(data["quality_score"]),
            computed_at=str(data["computed_at"]),
        )


def hamming_distance(hex_a: str, hex_b: str) -> int:
    """Return Hamming distance (0..64) between two 64-bit hex perceptual hashes."""
    return (int(hex_a, 16) ^ int(hex_b, 16)).bit_count()


def perceptual_distance(a: AssetMetrics, b: AssetMetrics) -> int:
    """Combined perceptual hash distance (0..64) blending pHash and dHash."""
    p_dist = hamming_distance(a.phash, b.phash)
    d_dist = hamming_distance(a.dhash, b.dhash)
    return int(round(0.50 * p_dist + 0.50 * d_dist))


def compute_dhash(gray: Image.Image) -> str:
    """Compute a 64-bit difference hash (dHash) from a grayscale Pillow image."""
    small = gray.resize((9, 8), Image.Resampling.LANCZOS)
    pixels = small.tobytes()
    bits = 0
    for row in range(8):
        offset = row * 9
        for col in range(8):
            bits = (bits << 1) | (1 if pixels[offset + col] < pixels[offset + col + 1] else 0)
    return f"{bits:016x}"


def compute_phash(gray: Image.Image) -> str:
    """Compute a 64-bit DCT perceptual hash (pHash) from a grayscale Pillow image."""
    small = gray.resize((_DCT_SIZE, _DCT_SIZE), Image.Resampling.LANCZOS)
    pixels = small.tobytes()

    # Separable 2D DCT-II: first transform each of 32 rows into 8 low-frequency bins.
    row_dct: list[list[float]] = []
    for y in range(_DCT_SIZE):
        row_offset = y * _DCT_SIZE
        row_vals = pixels[row_offset : row_offset + _DCT_SIZE]
        transformed_row: list[float] = []
        for u in range(_DCT_LOW):
            cos_u = _DCT_COS[u]
            total = 0.0
            for x in range(_DCT_SIZE):
                total += row_vals[x] * cos_u[x]
            transformed_row.append(total)
        row_dct.append(transformed_row)

    # Next transform each of the 8 columns (length 32) into 8 low-frequency bins.
    dct_8x8: list[float] = []
    for v in range(_DCT_LOW):
        cos_v = _DCT_COS[v]
        for u in range(_DCT_LOW):
            total = 0.0
            for y in range(_DCT_SIZE):
                total += row_dct[y][u] * cos_v[y]
            dct_8x8.append(total)

    # Exclude DC term (index 0) for median so pHash is invariant to global brightness shifts.
    ac_vals = dct_8x8[1:]
    med = median(ac_vals)

    bits = 0
    for idx, coeff in enumerate(dct_8x8):
        bit = 0 if idx == 0 else (1 if coeff > med else 0)
        bits = (bits << 1) | bit
    return f"{bits:016x}"


def _exposure_subscore(brightness: float) -> float:
    """Score mean luminance (0..255) on a 0..100 scale, penalizing very dark or blown-out frames."""
    if 55.0 <= brightness <= 200.0:
        return 100.0
    if brightness < 25.0:
        return max(0.0, (brightness / 25.0) * 30.0)
    if brightness < 55.0:
        return 30.0 + ((brightness - 25.0) / 30.0) * 70.0
    if brightness <= 235.0:
        return 30.0 + ((235.0 - brightness) / 35.0) * 70.0
    return max(0.0, ((255.0 - brightness) / 20.0) * 30.0)


def _contrast_subscore(contrast: float) -> float:
    """Score luminance stddev on a 0..100 scale so flat/blank/pocket shots score low."""
    if contrast < 12.0:
        return max(0.0, (contrast / 12.0) * 25.0)
    return min(100.0, 25.0 + ((contrast - 12.0) / 43.0) * 75.0)


def compute_quality_metrics(gray: Image.Image) -> tuple[float, float, float, float]:
    """Compute (sharpness, brightness, contrast, quality_score) from a grayscale image."""
    w, h = gray.size
    max_dim = max(w, h)
    if max_dim > 0 and max_dim != 256:
        scale = 256.0 / float(max_dim)
        new_w = max(8, int(round(w * scale)))
        new_h = max(8, int(round(h * scale)))
        norm = gray.resize((new_w, new_h), Image.Resampling.LANCZOS)
    else:
        norm = gray

    stat = ImageStat.Stat(norm)
    brightness = float(stat.mean[0])
    contrast = float(stat.stddev[0])

    # Laplacian variance measures high-frequency edge crispness.
    # Crop 1px border because Pillow Kernel leaves edge pixels unfiltered (avoiding offset artifacts).
    lap = norm.filter(_LAPLACIAN_KERNEL)
    if lap.width > 2 and lap.height > 2:
        lap = lap.crop((1, 1, lap.width - 1, lap.height - 1))
    lap_var = float(ImageStat.Stat(lap).var[0])
    sharpness = 100.0 * (1.0 - math.exp(-lap_var / 75.0))

    exposure_score = _exposure_subscore(brightness)
    contrast_score = _contrast_subscore(contrast)

    raw_score = 0.50 * sharpness + 0.25 * exposure_score + 0.25 * contrast_score
    exposure_gate = min(1.0, exposure_score / 40.0)
    contrast_gate = min(1.0, contrast_score / 30.0)
    quality_score = max(0.0, min(100.0, raw_score * exposure_gate * contrast_gate))

    return (
        round(sharpness, 2),
        round(brightness, 2),
        round(contrast, 2),
        round(quality_score, 2),
    )


def analyze_thumbnail_bytes(
    asset_id: str,
    image_bytes: bytes,
    *,
    computed_at: str | None = None,
) -> AssetMetrics:
    """Decode thumbnail bytes and compute perceptual hashes and quality metrics."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        oriented = ImageOps.exif_transpose(img)
        gray = oriented.convert("L")
        dhash = compute_dhash(gray)
        phash = compute_phash(gray)
        sharpness, brightness, contrast, quality_score = compute_quality_metrics(gray)

    return AssetMetrics(
        asset_id=asset_id,
        dhash=dhash,
        phash=phash,
        sharpness=sharpness,
        brightness=brightness,
        contrast=contrast,
        quality_score=quality_score,
        computed_at=computed_at or utc_now_iso(),
    )


def ensure_asset_metrics(
    asset_ids: Sequence[str],
    client: ImmichClient,
    ledger: Ledger,
    *,
    max_workers: int = 8,
    batch_write_size: int = 50,
    progress_cb: MetricsProgressCallback | None = None,
) -> dict[str, AssetMetrics]:
    """Ensure local perceptual & quality metrics exist for asset_ids, using SQLite cache.

    Cached entries are returned immediately without downloading thumbnails. Uncached
    thumbnails are fetched and analyzed with bounded concurrency and flushed to SQLite
    in batches on the main thread so progress is never lost on interruption.
    """
    unique_ids = list(dict.fromkeys(asset_ids))
    total = len(unique_ids)
    if total == 0:
        if progress_cb is not None:
            progress_cb(0, 0, 0)
        return {}

    raw_cached = ledger.get_asset_metrics_bulk(unique_ids)
    metrics_by_id: dict[str, AssetMetrics] = {
        aid: AssetMetrics.from_dict(row) for aid, row in raw_cached.items()
    }
    cached_count = len(metrics_by_id)
    missing_ids = [aid for aid in unique_ids if aid not in metrics_by_id]

    processed = cached_count
    if progress_cb is not None:
        progress_cb(processed, total, cached_count)

    if not missing_ids:
        return metrics_by_id

    def _fetch_and_analyze(aid: str) -> AssetMetrics | None:
        try:
            res = client.get_asset_thumbnail(aid, size="thumbnail")
        except (ImmichAPIError, ValueError) as exc:
            logger.debug("Failed to fetch thumbnail for asset %s: %s", aid, exc)
            return None
        if res is None:
            return None
        content, _content_type = res
        try:
            return analyze_thumbnail_bytes(aid, content)
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            logger.debug("Failed to decode thumbnail for asset %s: %s", aid, exc)
            return None

    pending_writes: list[dict[str, Any]] = []
    workers = max(1, min(max_workers, len(missing_ids)))

    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_to_id = {
            pool.submit(_fetch_and_analyze, aid): aid for aid in missing_ids
        }
        for future in as_completed(future_to_id):
            aid = future_to_id[future]
            try:
                metric = future.result()
            except Exception as exc:
                logger.debug("Unexpected error analyzing asset %s: %s", aid, exc)
                metric = None

            if metric is not None:
                metrics_by_id[aid] = metric
                pending_writes.append(metric.to_dict())
                if len(pending_writes) >= batch_write_size:
                    if not ledger.read_only:
                        ledger.save_asset_metrics_bulk(pending_writes)
                    pending_writes.clear()

            processed += 1
            if progress_cb is not None:
                progress_cb(processed, total, cached_count)

    if pending_writes and not ledger.read_only:
        ledger.save_asset_metrics_bulk(pending_writes)
        pending_writes.clear()

    return metrics_by_id
