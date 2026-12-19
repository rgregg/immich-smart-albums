# immich-smart-albums

Lightweight Python web app, CLI, and daily scheduler container that creates and maintains smart albums in [Immich](https://immich.app/) using a persistent SQLite ledger so photos you manually remove from an album are never re-added.

## Features

- **Built-in Web UI (`--serve`, default)**: Manage one or more independent smart albums directly from your browser — searchable Immich people picker with face thumbnails, pick an existing Immich album or create a new one, one-click **Screensaver Preset**, live async progress bars, funnel & collapsed burst previews, on-demand sync/rebuild, run history, and daily schedule controls.
- **100% Local Photo Curation & Burst Deduplication**: Zero external AI APIs — runs entirely on your server using Pillow:
  - **Screensaver & metadata filters**: `favorites_only`, `prioritize_favorites`, `skip_screenshots` (preserving real camera photos), EXIF-aware `orientation` (`any` / `landscape` / `portrait`), `min_width` / `min_height`, and `prefer_multiple_people`.
  - **Perceptual hash burst clustering**: Computes 64-bit dHash + DCT pHash locally on Immich thumbnails, groups rolling time bursts plus Immich `stackId`/`duplicateId` sets using greedy medoid clustering (no runaway chaining), and keeps only the best shot(s) per moment (`max_per_cluster`) and per local calendar day (`max_per_day`).
  - **Local visual quality scoring**: Scores sharpness (Laplacian variance), exposure, and contrast on a 0–100 scale (`min_quality_score`) to drop blurry, pitch-black, blown-out, or ultra-flat shots.
  - **Persistent SQLite metrics cache (`asset_metrics`)**: Analyzes uncached thumbnails with bounded concurrency and saves batches to `/data/state.db` so repeated dry-run previews while tuning thresholds complete in seconds with zero thumbnail re-downloads.
- **Safe Album Rebuild**: Replace an album's contents with newly curated rules via `POST /api/albums/{key}/rebuild` (calls `DELETE /api/albums/{id}/assets` to unlink from the album only — never deletes photos from your library), resets that album's ledger, and re-syncs with live progress.
- **Flexible smart-album rules**: Match one or more Immich people with `any` (OR) or `all` (AND) logic, filter by media type (`image`, `video`, `all`), exclude archived/hidden/locked/trashed assets, and apply a rolling `max_age_years` window (with leap-year Feb 29 safety).
- **Never re-adds removed photos**: Records every synced and pre-existing album asset in a persistent SQLite ledger (`/data/state.db`). If you curate an album in Immich and remove unwanted photos, subsequent syncs permanently skip them.
- **Late face-tag friendly**: Assets that do not match your criteria are never written to the ledger, so photos whose faces are tagged or merged later are automatically added on the next sync.
- **Safe dry-run previews**: Dry-run endpoints (`POST /api/albums/preview`, `POST /api/albums/{key}/dry-run`) and CLI `--dry-run` perform zero mutating HTTP requests and zero SQLite writes.
- **Immich v3+ ready**: Handles paginated `/api/people`, per-person OR unioning (since Immich `personIds` search is logical AND), `visibility: "timeline"` filtering (since Immich v3 metadata search ignores `isArchived`/`withArchived`), server-side UUID-validated thumbnail proxying (keeping `IMMICH_API_KEY` strictly server-side), and album asset listing via metadata search when `GET /api/albums/{id}` omits embedded assets.
- **Hardened container**: Python 3.12-slim non-root image (UID/GID `10001`) compatible with `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`, `/tmp` tmpfs, and built-in `/healthz` + `--healthcheck`.

## How the SQLite Database Works (`/data/state.db`)

SQLite (WAL mode) stores all durable state in one volume-backed database:

- `smart_albums`: All smart-album rules managed by the Web UI (keyed by a stable slug `key`, saving Immich person UUIDs so renaming a person or target album in Immich never loses state or ledger history).
- `app_settings`: Daily schedule settings (`schedule_enabled`, `schedule_time`, `run_on_startup`).
- `added_assets(album_key, asset_id, album_id, first_seen_at, source)`:
  - **Pre-existing album assets** are seeded with `source='existing'` on the first live run so photos that were already in the album stay excluded if removed later.
  - **Newly added assets** are recorded with `source='synced'` only when Immich reports `success: true` or `error: "duplicate"` in `PUT /api/albums/{id}/assets`. Failed additions are never recorded and will be retried on the next run.
  - **Non-matching assets** are never recorded, so late face recognition/merging still picks them up automatically.
- `asset_metrics(asset_id, dhash, phash, sharpness, brightness, contrast, quality_score, computed_at)`: Persistent cache of local perceptual hashes and visual quality scores so repeated previews and daily runs avoid re-downloading thumbnails.
- `sync_runs`: Audit log of every live sync run per album (counts, timestamps, status, and errors).

## Web UI & Integrated Daily Scheduler (`--serve`)

In `--serve` mode (the default Docker entrypoint), **no `config.yaml` is required** — just set `IMMICH_URL` and `IMMICH_API_KEY` in the environment and mount `/data`:

```bash
IMMICH_URL=https://photos.example.com \
IMMICH_API_KEY=... \
TZ=America/Los_Angeles \
  immich-smart-albums --serve --state ./state.db --port 8095
```

Open `http://localhost:8095` to:
- View Immich connection status and server version.
- Configure the daily sync schedule (local time via `TZ`, enabled toggle, `run_on_startup`) and trigger **Sync All Enabled**.
- Create, edit, pause/resume, preview (dry-run with sample thumbnails), sync, inspect history, reset ledger (with explicit confirmation), or delete smart-album rules.

If `CONFIG_PATH` points to an existing YAML file on first boot and `smart_albums` in SQLite is empty, its albums and schedule settings are imported automatically into SQLite once.

### REST API Endpoints

| Endpoint | Description |
| --- | --- |
| `GET /` | Bundled web UI |
| `GET /healthz` | DB read/write & scheduler health JSON |
| `GET /api/status` | Immich connectivity/version, schedule settings, next run time, sync lock state |
| `PUT /api/settings` | Update `schedule_enabled`, `schedule_time`, `run_on_startup` |
| `GET /api/immich/people` | List Immich people (`?refresh=1`, `?include_hidden=1`, `?include_unnamed=1`) |
| `GET /api/immich/people/{id}/thumbnail` | UUID-validated server-side proxy for person face thumbnails |
| `GET /api/immich/albums` | List existing Immich albums (`id`, `albumName`, `assetCount`) |
| `GET /api/immich/assets/{id}/thumbnail` | UUID-validated server-side proxy for asset thumbnails |
| `GET /api/albums` | List configured smart albums with ledger counts & latest run summary |
| `POST /api/albums` | Create a smart-album rule |
| `PUT /api/albums/{key}` | Update a smart-album rule (preserves `key` and ledger) |
| `DELETE /api/albums/{key}` | Delete a rule (`?clear_ledger=true` optional; never deletes Immich albums/photos) |
| `POST /api/albums/preview` | Read-only dry-run preview (`?async=1` supported) with funnel summary, sample winners, and collapsed burst previews |
| `POST /api/albums/{key}/dry-run` | Read-only dry-run for a saved smart album (`?async=1` supported) |
| `POST /api/albums/{key}/sync` | Run a live sync for one smart album (`?async=1` supported) |
| `POST /api/albums/{key}/rebuild` | Safely unlink existing album entries (`DELETE /api/albums/{id}/assets` only), reset album ledger, and re-sync asynchronously (requires `{"confirm": true}`) |
| `POST /api/sync-all` | Run a live sync for all enabled smart albums (`?async=1` supported) |
| `GET /api/jobs/{job_id}` | Poll live progress (`phase`, `processed`, `total`, `cached`, `message`, `result`) for async preview/sync/rebuild jobs |
| `GET /api/runs` | Recent sync run history (`?album_key=...&limit=50`) |
| `POST /api/albums/{key}/reset-ledger` | Clear `added_assets` for an album (requires `{"confirm": true}`) |

## Headless CLI & YAML Mode

Existing YAML-driven CLI and headless daemon workflows continue to work unchanged. See [config.example.yaml](config.example.yaml) for all YAML fields.

```bash
pip install -e ".[dev]"

# List named non-hidden people and their UUIDs (read-only)
IMMICH_URL=https://photos.example.com IMMICH_API_KEY=... \
  immich-smart-albums --list-people

# Preview what would be created/added without modifying Immich or SQLite
IMMICH_API_KEY=... \
  immich-smart-albums --config ./config.yaml --state ./state.db --once --dry-run

# Run a single live sync pass and exit (non-zero exit if any album errors)
IMMICH_API_KEY=... \
  immich-smart-albums --config ./config.yaml --state ./state.db --once

# Run headless on the YAML-configured schedule
IMMICH_API_KEY=... \
  immich-smart-albums --config ./config.yaml --state ./state.db --daemon

# Verify SQLite ledger health (and optionally /healthz HTTP endpoint)
immich-smart-albums --state /data/state.db --healthcheck
immich-smart-albums --state /data/state.db --healthcheck --healthcheck-http
```

> **Security**: Always supply your Immich API key via the `IMMICH_API_KEY` environment variable. Putting API keys or tokens in `config.yaml` is explicitly rejected, and the web UI never exposes `IMMICH_API_KEY` to browsers.

## Docker & Komodo Deployment

See [docker-compose.example.yml](docker-compose.example.yml) for a complete Komodo-ready Compose stack using:

- GitHub build context (`https://github.com/rgregg/immich-smart-albums.git#main`)
- Port `8095` for the built-in Web UI & `/healthz`
- Persistent volume at `/data` for `state.db` and the scheduler `heartbeat` file
- Hardened runtime (`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, `/tmp` tmpfs, UID/GID `10001`)

Build locally:

```bash
docker build -t immich-smart-albums:local .
```

Run in hardened Web UI mode:

```bash
docker run --rm -p 8095:8095 \
  --read-only --cap-drop ALL --security-opt no-new-privileges:true --tmpfs /tmp \
  -e TZ=America/Los_Angeles \
  -e IMMICH_URL=https://photos.example.com \
  -e IMMICH_API_KEY="..." \
  -v smart_albums_data:/data \
  immich-smart-albums:local
```

## Development & Tests

```bash
pytest
```

## License

MIT — see [LICENSE](LICENSE).
