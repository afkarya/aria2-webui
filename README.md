<p align="center">
  <img src="preview.png" alt="Aria2 Web UI preview" width="490">
</p>

# Aria2 Web UI

A self-contained web interface for scheduling and managing downloads with [aria2](https://aria2.github.io/).

## Features

- Schedule a daily start time; successful tasks leave the schedule, and unfinished links can retry at the next run
- Start downloads immediately
- Numbered, spaced link editor so each URL is easy to scan and edit
- Real-time progress tracking (speed, percentage, file size)
- Pause/resume individual downloads and schedules
- Edit scheduled tasks (URLs, destination, time)
- Retry failed links for a task or retry a single link
- Recent completion history and restart recovery using saved aria2 download IDs
- Progress ETA and countdown to scheduled start
- Path autocomplete with tab completion
- Auto path creation
- Path history across sessions
- Configurable download settings (connections, allocation, speed cap, retries, timeouts, headers)
- Responsive light/dark theme that follows the system preference
- Keyboard-friendly: labeled fields, visible focus, focus-trapped settings, `Ctrl+Enter` to start
- Tab title status indicator

## Requirements

- Python 3.8+
- aria2c (must be in PATH or accessible via `aria2c` command)
- Dependencies from `requirements.txt`

## Quick Start

```bash
pip install -r requirements.txt
python3 aria2-webui.py
```

Open http://localhost:5000 in your browser.

## Automatic Setup (recommended for non-technical users)

A single command installs everything: aria2, Python dependencies, a
configured `.env`, and a background service that survives reboots.

```bash
git clone https://github.com/afkarya/aria2-webui.git
cd aria2-webui
sudo bash setup.sh
```

The script will ask you a few questions:

- **Is an aria2 RPC server already running?** Say **yes** if you run one
  yourself (e.g. the aria2 AriaNG / Aria2-AriaNg setup); you'll be asked for
  its URL and secret. Say **no** (recommended on a fresh machine) and the app
  starts and supervises its **own built-in aria2** — no separate server needed.
- **Expose the web UI beyond this machine?** Say **yes** to reach it from
  other devices, or keep the default localhost-only access.

It supports Debian/Ubuntu, Arch, Fedora and OpenWrt, installs into
`/opt/aria2-webui`, and sets up a `systemd` service (a procd init script on
OpenWrt) that auto-starts at boot. The default installed task file is
`/opt/aria2-webui/aria_tasks.json`.
`sudo bash setup.sh --uninstall` removes the service and app files while
keeping configuration and downloads. If setup cannot confirm that the
service stopped, it leaves the app files in place.

### Upgrading an existing installation

After updating your checkout, run the same command:

```bash
sudo bash setup.sh
```

The installer keeps your bind address, ports, RPC settings, and custom `.env`
variables without prompting. Use `--reconfigure` to answer the setup questions
again, or pass a flag to change just one setting. It prepares any new Python
dependencies before stopping the service and restores the previous app and
service configuration if the update fails to start.

The task file and managed aria2 session stay where they are. With external
aria2, the daemon must be able to write the destinations, and the paths must
match on both sides.

If the task file cannot be read, the app stops before opening the web UI and
leaves the file intact. Check the service logs for the file path and error,
then repair or restore the file before restarting.

The queue runs one batch at a time. Pausing its current download holds that
slot until you resume or delete it. The queue shows notices for a paused
download and trouble saving the task file. If a download action is saved
but cannot be confirmed immediately, the app retries it against the same
aria2 download ID. Scheduled times are
in the server's timezone. To change that timezone, set `TZ` in the process
environment before starting the app.

## Configuration

All settings use environment variables with defaults:

| Variable | Default | Description |
|----------|---------|-------------|
| `ARIA2_MODE` | `auto` | `auto` detects an existing daemon or starts a local one; `managed` starts a local child process; `external` never starts aria2 |
| `ARIA2_RPC` | `http://localhost:6800/jsonrpc` | aria2 JSON-RPC endpoint |
| `ARIA2_SECRET` | *(empty)* | aria2 RPC secret token |
| `ARIA2_PORT` | `6800` | Port aria2c daemon listens on |
| `DB_FILE` | `aria_tasks.json` | Task persistence file |
| `DOWNLOAD_STALL_SECONDS` | `300` | Seconds before aborting stalled download |
| `CONNECTIONS_PER_SERVER` | `16` | Parallel connections per server (1–16) |
| `MIN_SPLIT_SIZE` | `8M` | Minimum segment size per split connection |
| `FILE_ALLOCATION` | `none` | `none`, `prealloc`, `falloc`, or `trunc` |
| `MAX_DOWNLOAD_LIMIT` | `0` | Speed cap per download (`0` = unlimited, e.g. `10M`) |
| `MAX_TRIES` | `5` | aria2 retry attempts (`0` = unlimited) |
| `RETRY_WAIT` | `0` | Seconds between retries |
| `CHECK_CERTIFICATE` | `false` | Verify TLS certificates (saved UI settings take precedence) |
| `CONNECT_TIMEOUT` | `60` | Connection timeout in seconds |
| `TIMEOUT` | `60` | Download timeout in seconds |
| `USER_AGENT` | *(empty)* | HTTP User-Agent for downloads |
| `REFERER` | *(empty)* | HTTP Referer for downloads |
| `REMOTE_TIME` | `false` | Preserve remote file timestamps |
| `HOST` | `127.0.0.1` | Web UI listen address |
| `PORT` | `5000` | Web UI listen port |

For external aria2, `ARIA2_SECRET` must match the daemon's RPC secret. Managed
aria2 generates an in-memory secret when one is not configured, and writes
its unfinished-download session next to the task file.

### Using an existing aria2c daemon

```bash
# Start your own aria2c first:
aria2c --enable-rpc --rpc-secret=mysecret --rpc-listen-port=6800 --daemon

# Then start the web UI:
ARIA2_MODE=external ARIA2_SECRET=mysecret python3 aria2-webui.py
```

### CLI options

```
python3 aria2-webui.py --help
```

| Option | Description |
|--------|-------------|
| `--host HOST` | Listen address (overrides `HOST` env var) |
| `--port PORT` | Listen port (overrides `PORT` env var) |
| `--rpc-url URL` | Override `ARIA2_RPC` |
| `--rpc-secret SECRET` | Override `ARIA2_SECRET` (prefer the environment or `.env` to keep secrets out of process arguments) |
| `--debug` | Enable debug logging |

## API Endpoints

| Method | Route | Description |
|--------|-------|-------------|
| GET | `/` | Web UI |
| GET | `/health` | On-demand readiness check: HTTP 503 while aria2 RPC is unavailable |
| GET/POST | `/settings` | Read/update download settings, persisted to task DB |
| GET | `/jobs` | List all jobs with progress |
| GET | `/completed` | List the 30 most recently completed tasks |
| GET | `/autocomplete?term=PATH` | Path tab-completion |
| POST | `/create_path` | Create a directory |
| POST | `/schedule` | Create a new download task |
| POST | `/edit/<job_id>` | Edit an existing task |
| POST | `/control/<action>/<job_id>` | Job control |

Active-download controls return HTTP 202 if the action was saved and is
still pending. `GET /jobs` includes the pending action on the task and
reports task-file write errors through the `X-Task-Save-Failed` header.

## Tests

```bash
python3 -m unittest discover -s tests
```

To regenerate the README screenshot using the current UI assets and sample
tasks, run `python3 generate_preview.py` with Chromium or Chrome on `PATH`.

## License

MIT
