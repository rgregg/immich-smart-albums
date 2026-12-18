"""Tests for YAML configuration loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from immich_smart_albums.config import ConfigError, get_api_key, load_config, slugify


def _write_cfg(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def test_load_valid_config_with_defaults(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        """
immich:
  url: https://photos.example.com/
albums:
  - name: Family Highlights
    people:
      - Alice
      - Bob
""",
    )
    cfg = load_config(cfg_path, env={})
    assert cfg.immich.url == "https://photos.example.com"
    assert cfg.immich.timeout == 30.0
    assert cfg.immich.verify_ssl is True
    assert cfg.schedule.time == "03:00"
    assert cfg.schedule.interval_minutes is None
    assert cfg.schedule.run_on_startup is False

    assert len(cfg.albums) == 1
    album = cfg.albums[0]
    assert album.key == "family-highlights"
    assert album.name == "Family Highlights"
    assert album.people == ("Alice", "Bob")
    assert album.create_if_missing is True
    assert album.match == "any"
    assert album.media_type == "image"
    assert album.include_archived is False
    assert album.include_hidden is False
    assert album.max_age_years == 10.0


def test_immich_url_env_override(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        """
immich:
  url: https://old.example.com
albums:
  - name: Family Highlights
    people: [Alice]
""",
    )
    cfg = load_config(cfg_path, env={"IMMICH_URL": "https://override.example.com/"})
    assert cfg.immich.url == "https://override.example.com"


@pytest.mark.parametrize("secret_field", ["api_key", "apiKey", "token", "secret"])
def test_refuses_hardcoded_secrets_in_config(tmp_path: Path, secret_field: str) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        f"""
immich:
  url: https://photos.example.com
  {secret_field}: super-secret-value
albums:
  - name: Family Highlights
    people: [Alice]
""",
    )
    with pytest.raises(ConfigError, match="IMMICH_API_KEY"):
        load_config(cfg_path, env={})


def test_get_api_key_requires_env() -> None:
    with pytest.raises(ConfigError, match="IMMICH_API_KEY"):
        get_api_key(env={})
    assert get_api_key(env={"IMMICH_API_KEY": "  test-key  "}) == "test-key"


def test_schedule_interval_and_validation(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        """
immich:
  url: https://photos.example.com
schedule:
  interval_hours: 6
  run_on_startup: true
albums:
  - name: Family Highlights
    people: [Alice]
    max_age_years: null
""",
    )
    cfg = load_config(cfg_path, env={})
    assert cfg.schedule.interval_minutes == 360.0
    assert cfg.schedule.time is None
    assert cfg.schedule.run_on_startup is True
    assert cfg.albums[0].max_age_years is None


def test_rejects_duplicate_album_keys(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        """
immich:
  url: https://photos.example.com
albums:
  - key: shared-key
    name: Album One
    people: [Alice]
  - key: shared-key
    name: Album Two
    people: [Bob]
""",
    )
    with pytest.raises(ConfigError, match="Duplicate album key"):
        load_config(cfg_path, env={})


def test_rejects_invalid_schedule_time(tmp_path: Path) -> None:
    cfg_path = _write_cfg(
        tmp_path,
        """
immich:
  url: https://photos.example.com
schedule:
  time: "25:99"
albums:
  - name: Family Highlights
    people: [Alice]
""",
    )
    with pytest.raises(ConfigError, match="HH:MM"):
        load_config(cfg_path, env={})


def test_slugify() -> None:
    assert slugify("Family Highlights 2026!") == "family-highlights-2026"
    with pytest.raises(ConfigError):
        slugify("!!!")
