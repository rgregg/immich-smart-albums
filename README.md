# immich-smart-albums

Lightweight Python CLI and daily daemon container that creates and maintains smart albums in [Immich](https://immich.app/) using a persistent SQLite ledger so photos you manually remove from an album are never re-added.

## Features

- **Flexible smart-album rules**: Match one or more Immich people with `any` (OR) or `all` (AND) logic, filter by media type (`image`, `video`, `all`), exclude archived/hidden/locked/trashed assets, and apply a rolling `max_age_years` window (with leap-year Feb 29 safety).
- **Never re-adds removed photos**: Records every synced and pre-existing album asset in a persistent SQLite ledger (`/data/state.db`). If you curate an album in Immich and remove unwanted photos, subsequent syncs permanently skip them.
- **Late face-tag friendly**: Assets that do not match your criteria are never written to the ledger, so photos whose faces are tagged or merged later are automatically added on the next sync.
- **Safe dry-run previews**: `--dry-run` performs zero mutating HTTP requests and zero SQLite writes while reporting album status, match counts, already-in-album counts, previously-removed counts, new additions, and oldest/newest new photo dates.
- **Immich v3+ ready**: Handles paginated `/api/people`, per-person OR unioning (since Immich `personIds` search is logical AND), `visibility: "timeline"` filtering (since Immich v3 metadata search ignores `isArchived`/`withArchived`), and album asset listing via metadata search when `GET /api/albums/{id}` omits embedded assets.
- **Hardened container**: Python 3.12-slim non-root image compatible with `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, `/tmp` tmpfs, and built-in `--healthcheck`.

## How the SQLite Ledger Works

The database at `/data/state.db` (WAL mode) maintains two tables:

- `added_assets(album_key, asset_id, album_id, first_seen_at, source)`:
  - **Pre-existing album assets** are seeded with `source='existing'` on the first live run so photos that were already in the album stay excluded if you remove them later.
  - **Newly added assets** are recorded with `source='synced'` only when Immich reports `success: true` or `error: "duplicate"` in `PUT /api/albums/{id}/assets`. Failed additions are never recorded and will be retried on the next run.
  - **Non-matching assets** are never recorded, so late face recognition/merging still picks them up automatically.
- `sync_runs(...)`: Audit log of every live sync run per album, including counts, status, and any error details.

Each album uses a stable `key` (defaulting to a slug of `name`) as the ledger key, so renaming an album in Immich won't lose ledger history as long as `key` stays the same.

## Configuration

See [config.example.yaml](config.example.yaml) for a full annotated example.

| Field | Default | Description |
| --- | --- | --- |
| `immich.url` | *(required)* | Immich base URL (overridden by `IMMICH_URL` env var) |
| `immich.timeout` | `30` | HTTP request timeout in seconds |
| `immich.verify_ssl` | `true` | Verify TLS certificates |
| `schedule.time` | `"03:00"` | Daily local wall-clock time (`HH:MM`, uses container `TZ`) |
| `schedule.interval_minutes` / `interval_hours` | `null` | Optional fixed interval override instead of daily `time` |
| `schedule.run_on_startup` | `false` | Whether `--daemon` runs immediately on startup |
| `albums[].key` | slug of `name` | Stable unique ledger key for the album |
| `albums[].name` | *(required)* | Exact Immich album name |
| `albums[].album_id` | `null` | Optional Immich album UUID override to disambiguate duplicate names |
| `albums[].create_if_missing` | `true` | Create the album in Immich if it does not exist |
| `albums[].people` | *(required)* | Non-empty list of non-hidden person names (case-insensitive exact match) or UUIDs |
| `albums[].match` | `"any"` | `"any"` (OR across people) or `"all"` (AND across people) |
| `albums[].media_type` | `"image"` | `"image"` (photos only), `"video"`, or `"all"` |
| `albums[].include_archived` | `false` | Include archived assets |
| `albums[].include_hidden` | `false` | Include hidden/non-timeline assets (trashed assets are always skipped) |
| `albums[].max_age_years` | `10` | Rolling lookback window in years, or `null` for no age cutoff |

> **Security**: Always supply your Immich API key via the `IMMICH_API_KEY` environment variable. Putting API keys or tokens in `config.yaml` is explicitly rejected.

## CLI Usage

Install locally for development or CLI use:

```bash
pip install -e ".[dev]"
```

Available flags (works as `immich-smart-albums` or `python -m immich_smart_albums`):

```bash
# List named non-hidden people and their UUIDs (read-only)
IMMICH_URL=https://photos.example.com IMMICH_API_KEY=... \
  immich-smart-albums --list-people

# Preview what would be created/added without modifying Immich or SQLite
IMMICH_API_KEY=... \
  immich-smart-albums --config ./config.yaml --state ./state.db --once --dry-run

# Run a single live sync pass and exit (non-zero exit if any album errors)
IMMICH_API_KEY=... \
  immich-smart-albums --config ./config.yaml --state ./state.db --once

# Run continuously on the configured schedule (handles SIGTERM/SIGINT cleanly)
IMMICH_API_KEY=... \
  immich-smart-albums --config ./config.yaml --state ./state.db --daemon

# Verify SQLite ledger health (and daemon heartbeat freshness when present)
immich-smart-albums --state /data/state.db --healthcheck
```

Environment variables: `IMMICH_API_KEY` (required), `IMMICH_URL` (overrides `immich.url`), `CONFIG_PATH` (default `/config/config.yaml`), `STATE_PATH` (default `/data/state.db`), `LOG_LEVEL` (default `INFO`), `TZ` (container timezone for daily schedule).

## Docker & Komodo Deployment

See [docker-compose.example.yml](docker-compose.example.yml) for a complete Komodo-ready Compose stack using:

- GitHub build context (`https://github.com/rgregg/immich-smart-albums.git#main`)
- Inline `configs:` mounting `/config/config.yaml`
- Persistent volume at `/data` for `state.db` and the daemon `heartbeat` file
- Hardened runtime (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `/tmp` tmpfs, UID/GID `10001`)

Build locally:

```bash
docker build -t immich-smart-albums:local .
```

Run a one-off dry run inside the container:

```bash
docker run --rm \
  -e IMMICH_API_KEY="..." \
  -v "$(pwd)/config.yaml:/config/config.yaml:ro" \
  -v smart_albums_data:/data \
  immich-smart-albums:local --once --dry-run
```

## Development & Tests

```bash
pytest
```

## License

MIT — see [LICENSE](LICENSE).
