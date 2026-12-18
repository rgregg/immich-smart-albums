"""Command-line interface for immich-smart-albums."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path
from typing import Sequence

from . import __version__
from .config import ConfigError, ImmichConfig, get_api_key, load_config
from .daemon import check_health, run_daemon
from .immich import ImmichAPIError, ImmichClient
from .ledger import Ledger
from .sync import sync_all_albums

logger = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="immich-smart-albums",
        description="Create and maintain Immich smart albums without re-adding removed photos.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("CONFIG_PATH", "/config/config.yaml"),
        help="Path to YAML config file (default: $CONFIG_PATH or /config/config.yaml)",
    )
    parser.add_argument(
        "--state",
        default=os.environ.get("STATE_PATH", "/data/state.db"),
        help="Path to SQLite state database (default: $STATE_PATH or /data/state.db)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        choices=("DEBUG", "INFO", "WARNING", "ERROR"),
        type=str.upper,
        help="Logging level (default: $LOG_LEVEL or INFO)",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--once",
        action="store_true",
        help="Run a single sync pass and exit (non-zero exit if any album errors).",
    )
    mode.add_argument(
        "--daemon",
        action="store_true",
        help="Run continuously on the configured daily/interval schedule.",
    )
    mode.add_argument(
        "--healthcheck",
        action="store_true",
        help="Verify SQLite ledger accessibility and (if present/required) daemon heartbeat freshness.",
    )
    mode.add_argument(
        "--list-people",
        action="store_true",
        help="List named non-hidden people from Immich and exit (read-only).",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview matches and additions without mutating Immich or writing to SQLite.",
    )
    parser.add_argument(
        "--require-heartbeat",
        action="store_true",
        help="With --healthcheck, fail if the daemon heartbeat file does not exist.",
    )
    return parser


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        force=True,
    )
    # Keep httpx request logs quiet unless DEBUG is requested.
    if level.upper() != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def _resolve_immich_config_for_list_people(config_path: str) -> ImmichConfig:
    if Path(config_path).is_file():
        return load_config(config_path).immich
    url = os.environ.get("IMMICH_URL", "").strip().rstrip("/")
    if url:
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ConfigError(
                f"IMMICH_URL must start with http:// or https://, got {url!r}."
            )
        return ImmichConfig(url=url)
    raise ConfigError(
        f"Configuration file not found ({config_path}) and IMMICH_URL is not set."
    )


def _cmd_list_people(config_path: str) -> int:
    immich_cfg = _resolve_immich_config_for_list_people(config_path)
    api_key = get_api_key()
    with ImmichClient(
        immich_cfg.url,
        api_key,
        timeout=immich_cfg.timeout,
        verify_ssl=immich_cfg.verify_ssl,
    ) as client:
        people = client.list_people(with_hidden=False)

    named = [
        p
        for p in people
        if not p.get("isHidden") and isinstance(p.get("name"), str) and p["name"].strip()
    ]
    named.sort(key=lambda p: (p["name"].strip().casefold(), str(p.get("id", ""))))

    if not named:
        print("No named non-hidden people found.")
        return 0

    name_width = max(len("NAME"), *(len(p["name"].strip()) for p in named))
    print(f"{'NAME':<{name_width}}  UUID")
    print(f"{'-' * name_width}  {'-' * 36}")
    for person in named:
        print(f"{person['name'].strip():<{name_width}}  {person['id']}")
    return 0


def _run_once(config_path: str, state_path: str, *, dry_run: bool) -> int:
    app_cfg = load_config(config_path)
    api_key = get_api_key()

    with (
        ImmichClient(
            app_cfg.immich.url,
            api_key,
            timeout=app_cfg.immich.timeout,
            verify_ssl=app_cfg.immich.verify_ssl,
        ) as client,
        Ledger(state_path, read_only=dry_run) as ledger,
    ):
        results = sync_all_albums(app_cfg, client, ledger, dry_run=dry_run)

    failed = [r for r in results if not r.ok]
    if failed:
        logger.error(
            "Sync completed with errors in %d of %d album(s).",
            len(failed),
            len(results),
        )
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    if args.healthcheck:
        ok, message = check_health(
            args.state,
            require_heartbeat=args.require_heartbeat,
        )
        if ok:
            logger.info("%s", message)
            return 0
        logger.error("%s", message)
        return 1

    if args.list_people:
        try:
            return _cmd_list_people(args.config)
        except (ConfigError, ImmichAPIError) as exc:
            logger.error("%s", exc)
            return 2 if isinstance(exc, ConfigError) else 1

    if args.daemon:
        if args.dry_run:
            logger.error("--dry-run cannot be combined with --daemon.")
            return 2
        try:
            app_cfg = load_config(args.config)
            # Validate IMMICH_API_KEY eagerly at daemon startup.
            get_api_key()
        except ConfigError as exc:
            logger.error("Configuration error: %s", exc)
            return 2

        def _scheduled_pass() -> bool:
            return _run_once(args.config, args.state, dry_run=False) == 0

        return run_daemon(app_cfg.schedule, _scheduled_pass, args.state)

    if args.once or args.dry_run:
        try:
            return _run_once(args.config, args.state, dry_run=args.dry_run)
        except ConfigError as exc:
            logger.error("Configuration error: %s", exc)
            return 2
        except ImmichAPIError as exc:
            logger.error("Immich API error: %s", exc)
            return 1

    parser.print_help()
    return 2
