"""Command-line interface for immich-smart-albums."""

from __future__ import annotations

import argparse
import logging
import os
from pathlib import Path
from typing import Sequence

import httpx

from . import __version__
from .config import ConfigError, ImmichConfig, get_api_key, load_config
from .daemon import check_health, run_daemon
from .immich import ImmichAPIError, ImmichClient
from .ledger import Ledger
from .sync import sync_all_albums

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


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
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", "0.0.0.0"),
        help="Bind host for --serve mode (default: $HOST or 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=_env_int("PORT", 8095),
        help="Bind port for --serve mode (default: $PORT or 8095)",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--serve",
        action="store_true",
        help="Run the built-in web UI, REST API, and integrated daily scheduler.",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="Run a single YAML-configured sync pass and exit (non-zero exit if any album errors).",
    )
    mode.add_argument(
        "--daemon",
        action="store_true",
        help="Run headless on the YAML-configured daily/interval schedule.",
    )
    mode.add_argument(
        "--healthcheck",
        action="store_true",
        help="Verify SQLite ledger accessibility and (if present/required) daemon/web health.",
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
    parser.add_argument(
        "--healthcheck-http",
        action="store_true",
        help="With --healthcheck, also verify http://127.0.0.1:<port>/healthz returns HTTP 200.",
    )
    parser.add_argument(
        "--healthcheck-url",
        default=None,
        help="With --healthcheck, verify this explicit /healthz URL returns HTTP 200.",
    )
    return parser


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
        force=True,
    )
    if level.upper() != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)
        logging.getLogger("httpcore").setLevel(logging.WARNING)


def _resolve_immich_config_env_or_file(config_path: str) -> ImmichConfig:
    if Path(config_path).is_file():
        return load_config(config_path).immich
    url = os.environ.get("IMMICH_URL", "").strip().rstrip("/")
    if url:
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ConfigError(
                f"IMMICH_URL must start with http:// or https://, got {url!r}."
            )
        verify_raw = os.environ.get("IMMICH_VERIFY_SSL", "true").strip().lower()
        verify_ssl = verify_raw not in ("0", "false", "no", "off")
        timeout_raw = os.environ.get("IMMICH_TIMEOUT", "30").strip()
        try:
            timeout = float(timeout_raw) if timeout_raw else 30.0
            if timeout <= 0:
                raise ValueError
        except ValueError as exc:
            raise ConfigError("IMMICH_TIMEOUT must be a positive number.") from exc
        return ImmichConfig(url=url, timeout=timeout, verify_ssl=verify_ssl)
    raise ConfigError(
        f"Configuration file not found ({config_path}) and IMMICH_URL is not set."
    )


def _cmd_list_people(config_path: str) -> int:
    immich_cfg = _resolve_immich_config_env_or_file(config_path)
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


def _check_http_health(url: str) -> tuple[bool, str]:
    try:
        resp = httpx.get(url, timeout=5.0)
    except httpx.HTTPError as exc:
        return False, f"HTTP healthcheck failed ({url}): {exc}"
    if resp.status_code != 200:
        return False, f"HTTP healthcheck returned {resp.status_code} ({url})."
    try:
        data = resp.json()
    except ValueError:
        return False, f"HTTP healthcheck returned invalid JSON ({url})."
    if data.get("status") != "ok":
        return False, f"HTTP healthcheck reported unhealthy status: {data}"
    return True, f"HTTP healthcheck OK ({url})."


def _cmd_serve(
    config_path: str,
    state_path: str,
    host: str,
    port: int,
    log_level: str,
) -> int:
    import uvicorn

    from .web import create_app, import_yaml_if_needed

    immich_cfg = _resolve_immich_config_env_or_file(config_path)
    api_key = get_api_key()
    import_yaml_if_needed(Path(state_path), config_path)

    app = create_app(
        immich_config=immich_cfg,
        api_key=api_key,
        state_path=state_path,
        enable_scheduler=True,
    )
    logger.info("Starting immich-smart-albums web UI on http://%s:%d", host, port)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_level=log_level.lower(),
        access_log=log_level.upper() == "DEBUG",
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(args.log_level)

    if args.healthcheck:
        hc_url = args.healthcheck_url
        if not hc_url and args.healthcheck_http:
            hc_url = f"http://127.0.0.1:{args.port}/healthz"

        if hc_url:
            http_ok, http_msg = _check_http_health(hc_url)
            if not http_ok:
                logger.error("%s", http_msg)
                return 1
            logger.info("%s", http_msg)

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

    if args.serve:
        if args.dry_run:
            logger.error("--dry-run cannot be combined with --serve.")
            return 2
        try:
            return _cmd_serve(
                args.config, args.state, args.host, args.port, args.log_level
            )
        except ConfigError as exc:
            logger.error("Configuration error: %s", exc)
            return 2

    if args.daemon:
        if args.dry_run:
            logger.error("--dry-run cannot be combined with --daemon.")
            return 2
        try:
            app_cfg = load_config(args.config)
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
