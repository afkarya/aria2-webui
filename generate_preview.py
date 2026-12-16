#!/usr/bin/env python3
"""Render preview.png from the current UI with realistic sample downloads.

Requires Chromium/Chrome on PATH.
Run with: python3 generate_preview.py [output.png]
"""

import argparse
from datetime import datetime, timedelta, timezone
import json
import shutil
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent


def sample_jobs():
    now = datetime.now(timezone.utc)
    next_run = now.replace(hour=23, minute=59, second=0, microsecond=0)
    if next_run <= now:
        next_run += timedelta(days=1)
    return [
        {
            "id": "preview-running",
            "time": "NOW",
            "folder": "/downloads/Series/Sample Show/Season 01",
            "urls": [
                "https://example.com/files/sample.s01e01.1080p.mkv",
                "https://example.com/files/sample.s01e02.1080p.mkv",
                "https://example.com/files/sample.s01e03.1080p.mkv",
                "https://example.com/files/sample.s01e04.1080p.mkv",
            ],
            "url_total": 10,
            "done_count": 3,
            "current_url": "https://example.com/files/sample.s01e04.1080p.mkv",
            "current_file": "sample.s01e04.1080p.mkv",
            "speed": "31.0 MB/s",
            "progress": 93.4,
            "size": "680.4 MB / 728.5 MB",
            "failed_urls": [],
            "failed_errors": {},
            "status": "running",
            "created_at": 1,
            "sched_paused": False,
        },
        {
            "id": "preview-paused",
            "time": "NOW",
            "folder": "/downloads/Movies/Sample Movie",
            "urls": ["https://example.com/files/sample.1080p.mkv"],
            "url_total": 2,
            "done_count": 1,
            "current_url": "https://example.com/files/sample.1080p.mkv",
            "current_file": "sample.1080p.mkv",
            "speed": "0 B/s",
            "progress": 41.2,
            "size": "2.1 GB / 5.4 GB",
            "failed_urls": [],
            "failed_errors": {},
            "status": "paused",
            "created_at": 2,
            "sched_paused": False,
        },
        {
            "id": "preview-waiting",
            "time": "23:59",
            "folder": "/downloads/Series/Another Show/Season 02",
            "urls": ["https://example.com/files/another.s02e01.mkv"],
            "url_total": 1,
            "done_count": 0,
            "current_url": "",
            "current_file": "",
            "speed": "0 B/s",
            "progress": 0,
            "size": "",
            "failed_urls": [],
            "failed_errors": {},
            "status": "waiting",
            "created_at": 3,
            "sched_paused": False,
            "next_run_at": next_run.isoformat(),
            "schedule_timezone": "UTC",
        },
        {
            "id": "preview-failed",
            "time": "02:30",
            "folder": "/downloads/Movies/Other Movie",
            "urls": ["https://example.com/files/other-movie-1080p.mkv"],
            "url_total": 3,
            "done_count": 1,
            "current_url": "",
            "current_file": "",
            "speed": "0 B/s",
            "progress": 0,
            "size": "",
            "failed_urls": ["https://example.com/files/other-movie-1080p.mkv"],
            "failed_errors": {
                "https://example.com/files/other-movie-1080p.mkv": "Connection timed out"
            },
            "status": "failed",
            "created_at": 4,
            "sched_paused": False,
        },
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", nargs="?", type=Path, default=ROOT / "preview.png")
    parser.add_argument("--width", type=int, default=1000, help="Screenshot viewport width")
    parser.add_argument("--height", type=int, default=1450, help="Screenshot viewport height")
    parser.add_argument("--theme", choices=("dark", "light"), default="dark", help="Color scheme to render")
    args = parser.parse_args()

    browser = next(
        (shutil.which(name) for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable") if shutil.which(name)),
        None,
    )
    if not browser:
        parser.error("Chromium or Google Chrome must be installed and available on PATH")

    html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
    marker = "<!-- PREVIEW_FIXTURE -->"
    if html.count(marker) != 1:
        parser.error("Expected one preview fixture marker in templates/index.html")
    fixture_script = """<script>
const previewJobs = __PREVIEW_JOBS__;
window.fetch = async (url) => {
  const path = String(url);
  const payload = path.startsWith('/jobs') ? previewJobs
    : path.startsWith('/autocomplete') ? {paths: [], exists: true}
    : path.startsWith('/completed') ? []
    : {settings: {}};
  return new Response(JSON.stringify(payload), {status: 200, headers: {'Content-Type': 'application/json'}});
};
document.addEventListener('DOMContentLoaded', () => {
  document.querySelector('#dest_folder').value = '/downloads/Series/Sample Show/Season 01';
  const urls = document.querySelector('#urls');
  urls.value = 'https://example.com/files/sample.s01e01.1080p.mkv\\nhttps://example.com/files/sample.s01e02.1080p.mkv\\nhttps://example.com/files/sample.s01e03.1080p.mkv\\nhttps://example.com/files/sample.s01e04.1080p.mkv';
  urls.dispatchEvent(new Event('input'));
  document.querySelector('#start_time').value = '23:59';
});
</script>
""".replace("__PREVIEW_JOBS__", json.dumps(sample_jobs()))
    html = html.replace(marker, fixture_script)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="aria2-preview-") as temp_dir:
        page = Path(temp_dir) / "preview.html"
        page.write_text(html, encoding="utf-8")
        shutil.copytree(ROOT / "static", Path(temp_dir) / "static")
        command = [
            browser,
            "--headless",
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--force-{args.theme}-mode",
            "--allow-file-access-from-files",
            f"--window-size={args.width},{args.height}",
            "--virtual-time-budget=1600",
            f"--user-data-dir={Path(temp_dir) / 'profile'}",
            f"--screenshot={args.output.resolve()}",
            page.as_uri(),
        ]
        subprocess.run(command, check=True)
    print(f"Wrote {args.output}")


if __name__ == "__main__":
    main()
