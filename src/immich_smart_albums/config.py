"""Configuration loading and validation for immich-smart-albums."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Mapping

import yaml

MatchMode = Literal["any", "all"]
MediaType = Literal["image", "video", "all"]
Orientation = Literal["any", "landscape", "portrait"]

SCREENSAVER_PRESET: dict[str, Any] = {
    "curation_enabled": True,
    "favorites_only": False,
    "prioritize_favorites": True,
    "skip_screenshots": True,
    "orientation": "landscape",
    "min_width": 1200,
    "min_height": 800,
    "prefer_multiple_people": True,
    "dedup_enabled": True,
    "burst_window_minutes": 15,
    "similarity_threshold": 12,
    "max_per_cluster": 1,
    "max_per_day": 4,
    "min_quality_score": 35.0,
}

CURATION_FIELD_NAMES: tuple[str, ...] = (
    "curation_enabled",
    "favorites_only",
    "prioritize_favorites",
    "skip_screenshots",
    "orientation",
    "min_width",
    "min_height",
    "prefer_multiple_people",
    "dedup_enabled",
    "burst_window_minutes",
    "similarity_threshold",
    "max_per_cluster",
    "max_per_day",
    "min_quality_score",
)

_FORBIDDEN_SECRET_KEYS = frozenset(
    {"api_key", "apikey", "api-key", "token", "secret", "password"}
)
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


class ConfigError(ValueError):
    """Raised when configuration is invalid or missing required fields."""


def slugify(value: str) -> str:
    """Convert a human-readable name into a stable lowercase slug."""
    slug = _SLUG_NON_ALNUM_RE.sub("-", value.strip().lower()).strip("-")
    if not slug:
        raise ConfigError(
            f"Cannot derive a valid album key from {value!r}; please set an explicit 'key'."
        )
    return slug


@dataclass(frozen=True)
class ImmichConfig:
    url: str
    timeout: float = 30.0
    verify_ssl: bool = True


@dataclass(frozen=True)
class ScheduleConfig:
    time: str | None = "03:00"
    interval_minutes: float | None = None
    run_on_startup: bool = False


@dataclass(frozen=True)
class CurationConfig:
    curation_enabled: bool = False
    favorites_only: bool = False
    prioritize_favorites: bool = True
    skip_screenshots: bool = True
    orientation: Orientation = "any"
    min_width: int | None = None
    min_height: int | None = None
    prefer_multiple_people: bool = True
    dedup_enabled: bool = True
    burst_window_minutes: int = 15
    similarity_threshold: int = 12
    max_per_cluster: int = 1
    max_per_day: int | None = None
    min_quality_score: float | None = None

    @property
    def needs_visual_analysis(self) -> bool:
        """Whether local thumbnail fingerprinting / quality scoring is required."""
        return self.curation_enabled and (
            self.dedup_enabled or self.min_quality_score is not None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "curation_enabled": self.curation_enabled,
            "favorites_only": self.favorites_only,
            "prioritize_favorites": self.prioritize_favorites,
            "skip_screenshots": self.skip_screenshots,
            "orientation": self.orientation,
            "min_width": self.min_width,
            "min_height": self.min_height,
            "prefer_multiple_people": self.prefer_multiple_people,
            "dedup_enabled": self.dedup_enabled,
            "burst_window_minutes": self.burst_window_minutes,
            "similarity_threshold": self.similarity_threshold,
            "max_per_cluster": self.max_per_cluster,
            "max_per_day": self.max_per_day,
            "min_quality_score": self.min_quality_score,
        }


@dataclass(frozen=True)
class AlbumConfig:
    key: str
    name: str
    people: tuple[str, ...]
    album_id: str | None = None
    create_if_missing: bool = True
    match: MatchMode = "any"
    media_type: MediaType = "image"
    include_archived: bool = False
    include_hidden: bool = False
    max_age_years: float | None = 10.0
    curation: CurationConfig = field(default_factory=CurationConfig)


@dataclass(frozen=True)
class AppConfig:
    immich: ImmichConfig
    schedule: ScheduleConfig = field(default_factory=ScheduleConfig)
    albums: tuple[AlbumConfig, ...] = ()


def _require_mapping(value: Any, context: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"Expected mapping for {context}, got {type(value).__name__}")
    return value


def _require_bool(value: Any, context: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"Expected boolean for {context}, got {type(value).__name__}")
    return value


def _parse_immich_config(
    raw: Any, env: Mapping[str, str]
) -> ImmichConfig:
    section = _require_mapping(raw or {}, "immich")
    for k in section:
        if str(k).strip().lower() in _FORBIDDEN_SECRET_KEYS:
            raise ConfigError(
                f"Refusing to load secret key {k!r} from config file. "
                "Set IMMICH_API_KEY in the environment instead."
            )

    raw_url = env.get("IMMICH_URL") or section.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise ConfigError(
            "Immich URL is required (set immich.url in config.yaml or IMMICH_URL env var)."
        )
    url = raw_url.strip().rstrip("/")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ConfigError(
            f"Immich URL must start with http:// or https://, got {url!r}."
        )

    timeout = section.get("timeout", 30.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise ConfigError("immich.timeout must be a positive number.")

    verify_ssl = section.get("verify_ssl", True)
    verify_ssl = _require_bool(verify_ssl, "immich.verify_ssl")

    return ImmichConfig(url=url, timeout=float(timeout), verify_ssl=verify_ssl)


def _parse_schedule_config(raw: Any) -> ScheduleConfig:
    if raw is None:
        return ScheduleConfig()
    section = _require_mapping(raw, "schedule")

    run_on_startup = _require_bool(
        section.get("run_on_startup", False), "schedule.run_on_startup"
    )

    interval_minutes: float | None = None
    has_interval_minutes = section.get("interval_minutes") is not None
    has_interval_hours = section.get("interval_hours") is not None
    if has_interval_minutes and has_interval_hours:
        raise ConfigError(
            "Specify only one of schedule.interval_minutes or schedule.interval_hours."
        )
    if has_interval_minutes:
        val = section["interval_minutes"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            raise ConfigError("schedule.interval_minutes must be a positive number.")
        interval_minutes = float(val)
    elif has_interval_hours:
        val = section["interval_hours"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or val <= 0:
            raise ConfigError("schedule.interval_hours must be a positive number.")
        interval_minutes = float(val) * 60.0

    raw_time = section.get("time")
    if raw_time is None:
        schedule_time = None if interval_minutes is not None else "03:00"
    else:
        if not isinstance(raw_time, str) or not _TIME_RE.match(raw_time.strip()):
            raise ConfigError(
                f"schedule.time must be in 24-hour HH:MM format (e.g. '03:00'), got {raw_time!r}."
            )
        schedule_time = raw_time.strip()

    return ScheduleConfig(
        time=schedule_time,
        interval_minutes=interval_minutes,
        run_on_startup=run_on_startup,
    )


def _parse_optional_positive_int(
    value: Any, context: str, *, allow_zero: bool = False
) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ConfigError(f"{context} must be an integer or null.")
    if isinstance(value, float):
        if not value.is_integer():
            raise ConfigError(f"{context} must be an integer or null.")
        parsed = int(value)
    elif isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = int(value.strip())
        except ValueError as exc:
            raise ConfigError(f"{context} must be an integer or null.") from exc
    else:
        raise ConfigError(f"{context} must be an integer or null.")

    min_val = 0 if allow_zero else 1
    if parsed < min_val:
        raise ConfigError(f"{context} must be >= {min_val} or null.")
    return parsed


def validate_curation_fields(
    raw: Mapping[str, Any], *, context: str = "curation"
) -> CurationConfig:
    """Validate and normalize curation configuration fields from YAML or API."""
    defaults = CurationConfig()

    def _get_bool(name: str, default: bool) -> bool:
        val = raw.get(name, default)
        if not isinstance(val, bool):
            raise ConfigError(f"{context}.{name} must be a boolean.")
        return val

    curation_enabled = _get_bool("curation_enabled", defaults.curation_enabled)
    favorites_only = _get_bool("favorites_only", defaults.favorites_only)
    prioritize_favorites = _get_bool(
        "prioritize_favorites", defaults.prioritize_favorites
    )
    skip_screenshots = _get_bool("skip_screenshots", defaults.skip_screenshots)
    prefer_multiple_people = _get_bool(
        "prefer_multiple_people", defaults.prefer_multiple_people
    )
    dedup_enabled = _get_bool("dedup_enabled", defaults.dedup_enabled)

    raw_orientation = raw.get("orientation", defaults.orientation)
    if raw_orientation is None or raw_orientation == "":
        orientation = "any"
    else:
        orientation = str(raw_orientation).strip().lower()
    if orientation not in ("any", "landscape", "portrait"):
        raise ConfigError(
            f"{context}.orientation must be 'any', 'landscape', or 'portrait', got {orientation!r}."
        )

    min_width = _parse_optional_positive_int(
        raw.get("min_width", defaults.min_width), f"{context}.min_width"
    )
    min_height = _parse_optional_positive_int(
        raw.get("min_height", defaults.min_height), f"{context}.min_height"
    )

    burst_window_minutes = _parse_optional_positive_int(
        raw.get("burst_window_minutes", defaults.burst_window_minutes),
        f"{context}.burst_window_minutes",
    )
    if burst_window_minutes is None:
        burst_window_minutes = defaults.burst_window_minutes

    similarity_threshold = _parse_optional_positive_int(
        raw.get("similarity_threshold", defaults.similarity_threshold),
        f"{context}.similarity_threshold",
        allow_zero=True,
    )
    if similarity_threshold is None:
        similarity_threshold = defaults.similarity_threshold
    if similarity_threshold > 64:
        raise ConfigError(f"{context}.similarity_threshold must be between 0 and 64.")

    max_per_cluster = _parse_optional_positive_int(
        raw.get("max_per_cluster", defaults.max_per_cluster),
        f"{context}.max_per_cluster",
    )
    if max_per_cluster is None:
        max_per_cluster = defaults.max_per_cluster

    max_per_day = _parse_optional_positive_int(
        raw.get("max_per_day", defaults.max_per_day), f"{context}.max_per_day"
    )

    raw_min_q = raw.get("min_quality_score", defaults.min_quality_score)
    min_quality_score: float | None
    if raw_min_q is None or raw_min_q == "":
        min_quality_score = None
    elif isinstance(raw_min_q, bool):
        raise ConfigError(
            f"{context}.min_quality_score must be a number between 0 and 100 or null."
        )
    else:
        try:
            parsed_q = float(raw_min_q)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                f"{context}.min_quality_score must be a number between 0 and 100 or null."
            ) from exc
        if parsed_q < 0.0 or parsed_q > 100.0:
            raise ConfigError(
                f"{context}.min_quality_score must be between 0 and 100 or null."
            )
        min_quality_score = parsed_q

    return CurationConfig(
        curation_enabled=curation_enabled,
        favorites_only=favorites_only,
        prioritize_favorites=prioritize_favorites,
        skip_screenshots=skip_screenshots,
        orientation=orientation,  # type: ignore[arg-type]
        min_width=min_width,
        min_height=min_height,
        prefer_multiple_people=prefer_multiple_people,
        dedup_enabled=dedup_enabled,
        burst_window_minutes=burst_window_minutes,
        similarity_threshold=similarity_threshold,
        max_per_cluster=max_per_cluster,
        max_per_day=max_per_day,
        min_quality_score=min_quality_score,
    )


def _extract_curation_mapping(section: Mapping[str, Any], ctx: str) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    nested = section.get("curation")
    if nested is not None:
        nested_map = _require_mapping(nested, f"{ctx}.curation")
        for k, v in nested_map.items():
            if k == "enabled":
                merged["curation_enabled"] = v
            else:
                merged[k] = v
    for field_name in CURATION_FIELD_NAMES:
        if field_name in section:
            merged[field_name] = section[field_name]
    return merged


def _parse_album_config(raw: Any, index: int) -> AlbumConfig:
    ctx = f"albums[{index}]"
    section = _require_mapping(raw, ctx)

    name = section.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ConfigError(f"{ctx}.name must be a non-empty string.")
    name = name.strip()

    raw_key = section.get("key")
    if raw_key is None:
        key = slugify(name)
    else:
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ConfigError(f"{ctx}.key must be a non-empty string.")
        key = raw_key.strip()

    album_id = section.get("album_id")
    if album_id is not None:
        if not isinstance(album_id, str) or not album_id.strip():
            raise ConfigError(f"{ctx}.album_id must be a non-empty string when set.")
        album_id = album_id.strip()

    create_if_missing = _require_bool(
        section.get("create_if_missing", True), f"{ctx}.create_if_missing"
    )

    raw_people = section.get("people")
    if not isinstance(raw_people, list) or not raw_people:
        raise ConfigError(f"{ctx}.people must be a non-empty list of names or UUIDs.")
    people: list[str] = []
    for p_idx, entry in enumerate(raw_people):
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigError(f"{ctx}.people[{p_idx}] must be a non-empty string.")
        people.append(entry.strip())

    match = str(section.get("match", "any")).strip().lower()
    if match not in ("any", "all"):
        raise ConfigError(f"{ctx}.match must be 'any' or 'all', got {match!r}.")

    media_type = str(section.get("media_type", "image")).strip().lower()
    if media_type not in ("image", "video", "all"):
        raise ConfigError(
            f"{ctx}.media_type must be 'image', 'video', or 'all', got {media_type!r}."
        )

    include_archived = _require_bool(
        section.get("include_archived", False), f"{ctx}.include_archived"
    )
    include_hidden = _require_bool(
        section.get("include_hidden", False), f"{ctx}.include_hidden"
    )

    if "max_age_years" in section:
        raw_max_age = section["max_age_years"]
        if raw_max_age is None:
            max_age_years: float | None = None
        elif isinstance(raw_max_age, bool) or not isinstance(raw_max_age, (int, float)):
            raise ConfigError(f"{ctx}.max_age_years must be a positive number or null.")
        elif raw_max_age <= 0:
            raise ConfigError(f"{ctx}.max_age_years must be greater than 0 or null.")
        else:
            max_age_years = float(raw_max_age)
    else:
        max_age_years = 10.0

    curation_raw = _extract_curation_mapping(section, ctx)
    curation_cfg = validate_curation_fields(curation_raw, context=f"{ctx}.curation")

    return AlbumConfig(
        key=key,
        name=name,
        people=tuple(people),
        album_id=album_id,
        create_if_missing=create_if_missing,
        match=match,  # type: ignore[arg-type]
        media_type=media_type,  # type: ignore[arg-type]
        include_archived=include_archived,
        include_hidden=include_hidden,
        max_age_years=max_age_years,
        curation=curation_cfg,
    )


def load_config(
    path: str | Path, env: Mapping[str, str] | None = None
) -> AppConfig:
    """Load and validate an AppConfig from a YAML file."""
    env_map = os.environ if env is None else env
    cfg_path = Path(path)
    if not cfg_path.is_file():
        raise ConfigError(f"Configuration file not found: {cfg_path}")

    try:
        raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Failed to parse YAML in {cfg_path}: {exc}") from exc

    if raw is None:
        raise ConfigError(f"Configuration file is empty: {cfg_path}")

    root = _require_mapping(raw, "config root")
    for k in root:
        if str(k).strip().lower() in _FORBIDDEN_SECRET_KEYS:
            raise ConfigError(
                f"Refusing to load secret key {k!r} from config file. "
                "Set IMMICH_API_KEY in the environment instead."
            )

    immich_cfg = _parse_immich_config(root.get("immich"), env_map)
    schedule_cfg = _parse_schedule_config(root.get("schedule"))

    raw_albums = root.get("albums")
    if not isinstance(raw_albums, list) or not raw_albums:
        raise ConfigError("config.albums must be a non-empty list of album definitions.")

    albums: list[AlbumConfig] = []
    seen_keys: set[str] = set()
    for idx, item in enumerate(raw_albums):
        album = _parse_album_config(item, idx)
        if album.key in seen_keys:
            raise ConfigError(
                f"Duplicate album key {album.key!r}; every album must have a unique key."
            )
        seen_keys.add(album.key)
        albums.append(album)

    return AppConfig(
        immich=immich_cfg,
        schedule=schedule_cfg,
        albums=tuple(albums),
    )


def get_api_key(env: Mapping[str, str] | None = None) -> str:
    """Read the Immich API key strictly from IMMICH_API_KEY."""
    env_map = os.environ if env is None else env
    key = env_map.get("IMMICH_API_KEY", "").strip()
    if not key:
        raise ConfigError(
            "IMMICH_API_KEY environment variable is required and must be non-empty."
        )
    return key
