#!/usr/bin/env python3
import os
import sys
import subprocess
import uuid
import json
import time
import threading
import signal
from contextlib import suppress
import logging
import argparse
import tempfile
import re
from functools import wraps
from ipaddress import ip_address
from urllib.parse import urlsplit

import requests
from flask import Flask, render_template, request, jsonify
from flask_apscheduler import APScheduler
from urllib3.exceptions import MaxRetryError, NewConnectionError

# ── Load .env file from script directory ─────────────────────────────

def _load_dotenv():
    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, val = line.partition("=")
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass

_load_dotenv()

# ── Logging ──────────────────────────────────────────────────────────

log = logging.getLogger("aria2-webui")


# ── Config from env vars with sane defaults ──────────────────────────

def _env_int(key, default):
    val = os.environ.get(key, "")
    if not val:
        return default
    try:
        return int(val)
    except ValueError:
        log.error("Invalid integer for %s=%r — using default %d", key, val, default)
        return default


def _env_bool(key, default):
    val = os.environ.get(key, "")
    if not val:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


_ARIA2_RPC = os.environ.get("ARIA2_RPC", "http://localhost:6800/jsonrpc")
_ARIA2_SECRET = os.environ.get("ARIA2_SECRET", "")
_ARIA2_PORT = _env_int("ARIA2_PORT", 6800)
_DB_FILE = os.environ.get("DB_FILE", "aria_tasks.json")
_DOWNLOAD_STALL_SECONDS = _env_int("DOWNLOAD_STALL_SECONDS", 300)
_RPC_RECOVERY_SECONDS = 60
_ARIA2_MODE = os.environ.get("ARIA2_MODE", "auto").strip().lower()
# Parallel connections per server — bypasses per-connection speed throttling
# (tunable from the web UI, persisted to _DB_FILE)
_SETTINGS = {
    "connections_per_server": min(16, max(1, _env_int("CONNECTIONS_PER_SERVER", 16))),
    "min_split_size": os.environ.get("MIN_SPLIT_SIZE", "8M"),
    "file_allocation": os.environ.get("FILE_ALLOCATION", "none").strip().lower(),
    "max_download_limit": os.environ.get("MAX_DOWNLOAD_LIMIT", "0").strip().upper(),
    "max_tries": _env_int("MAX_TRIES", 5),
    "retry_wait": _env_int("RETRY_WAIT", 0),
    "check_certificate": _env_bool("CHECK_CERTIFICATE", False),
    "connect_timeout": _env_int("CONNECT_TIMEOUT", 60),
    "timeout": _env_int("TIMEOUT", 60),
    "user_agent": os.environ.get("USER_AGENT", ""),
    "referer": os.environ.get("REFERER", ""),
    "remote_time": _env_bool("REMOTE_TIME", False),
}

# Reuse one TCP connection for the frequent aria2 RPC polls. A lock keeps the
# shared session safe when download operations and HTTP requests overlap.
_RPC_SESSION = requests.Session()
_RPC_LOCK = threading.Lock()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # 2 MB
scheduler = APScheduler()

# ── Thread safety ────────────────────────────────────────────────────

_status_lock = threading.Lock()
_supervisor_lock = threading.RLock()
_file_lock = threading.Lock()
_cron_lock = threading.Lock()           # protects job_cron_params + scheduler mutations
_shutdown_flag = threading.Event()

# ── In-memory state ──────────────────────────────────────────────────

job_status = {}             # {jid: {status, progress, …}}
job_cron_params = {}        # {jid: {"hour": h, "minute": m, "is_now": bool}} — avoids trigger internals
_aria2_conf_path = None     # path to temp aria2.conf (so secret stays off cmdline)
_aria2_process = None
_owns_aria2 = False
_worker = None
_completed_jobs = []
_task_save_failed = False


# ══════════════════════════════════════════════════════════════════════
#  ARIA2  RPC  HELPERS
# ══════════════════════════════════════════════════════════════════════

class RPCUnavailable(Exception):
    pass


class RPCNotConnected(RPCUnavailable):
    """The request could not open a connection, so it was not sent."""


class RPCRejected(Exception):
    pass


def _rpc(method, params=None, *, strict=False):
    payload = {
        "jsonrpc": "2.0",
        "id": "aria2",
        "method": method,
        "params": [f"token:{_ARIA2_SECRET}"] + (params or []),
    }
    try:
        with _RPC_LOCK:
            r = _RPC_SESSION.post(_ARIA2_RPC, json=payload, timeout=5)
        data = r.json()
        if not isinstance(data, dict):
            raise RPCUnavailable("Invalid JSON-RPC response")
        if data.get("jsonrpc") == "2.0" and data.get("id") == payload["id"] and "error" in data:
            error = data["error"]
            raise RPCRejected(error.get("message", "") if isinstance(error, dict) else "")
        r.raise_for_status()
        if "result" not in data:
            raise RPCUnavailable("Missing JSON-RPC result")
        return data["result"]
    except (requests.RequestException, RPCUnavailable) as e:
        if strict:
            if isinstance(e, requests.ConnectionError) and e.request is not None and e.request.url == _ARIA2_RPC:
                reason = e.args[0] if e.args else None
                if isinstance(e, requests.ConnectTimeout) or (
                    isinstance(reason, MaxRetryError) and isinstance(reason.reason, NewConnectionError)
                ):
                    raise RPCNotConnected("Could not connect to aria2 RPC") from e
            raise RPCUnavailable("Could not reach aria2 RPC") from e
        log.warning("RPC unavailable [%s]", method)
    except RPCRejected:
        if strict:
            raise
        log.warning("RPC rejected [%s]", method)


def _aria2_version():
    return _rpc("aria2.getVersion")


# ── Daemon startup with retry loop ───────────────────────────────────

def _start_aria2_daemon():
    global _aria2_conf_path, _aria2_process

    if not _owns_aria2 or (_aria2_process is not None and _aria2_process.poll() is None):
        return

    session_path = os.path.abspath(_DB_FILE + ".aria2-session")
    try:
        if _aria2_conf_path is None:
            fd, _aria2_conf_path = tempfile.mkstemp(suffix=".conf", prefix="aria2_webui_")
            with os.fdopen(fd, "w") as f:
                f.write(f"rpc-secret={_ARIA2_SECRET}\n")
                f.write(f"rpc-listen-port={_ARIA2_PORT}\n")
                f.write("rpc-listen-all=false\n")
        fd = os.open(session_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        log.info("Starting managed aria2c")
        _aria2_process = subprocess.Popen(
            ["aria2c", "--enable-rpc", f"--conf-path={_aria2_conf_path}",
             f"--input-file={session_path}", f"--save-session={session_path}",
             "--save-session-interval=15"],
            stdout=subprocess.DEVNULL,
        )
    except OSError as e:
        log.error("Could not start managed aria2: %s", e)


def _apply_settings(data):
    """Validate + merge new settings into the runtime _SETTINGS dict."""
    if not isinstance(data, dict):
        return

    def as_bool(val):
        if isinstance(val, bool):
            return val
        return str(val).strip().lower() in ("1", "true", "yes", "on")

    try:
        conns = int(data.get("connections_per_server",
                            _SETTINGS["connections_per_server"]))
        if conns >= 1:
            _SETTINGS["connections_per_server"] = min(conns, 16)
    except (TypeError, ValueError):
        pass
    try:
        mss = str(data.get("min_split_size", _SETTINGS["min_split_size"])).strip()
        if re.fullmatch(r"\d+[MKG]", mss, re.IGNORECASE):
            _SETTINGS["min_split_size"] = mss.upper()
    except (TypeError, ValueError):
        pass

    alloc = str(data.get("file_allocation", _SETTINGS["file_allocation"])).strip().lower()
    if alloc in ("none", "prealloc", "falloc", "trunc"):
        _SETTINGS["file_allocation"] = alloc

    limit = str(data.get("max_download_limit", _SETTINGS["max_download_limit"])).strip().upper()
    if re.fullmatch(r"(0|\d+[KMG])", limit):
        _SETTINGS["max_download_limit"] = limit

    for key, low, high in (("max_tries", 0, 64), ("retry_wait", 0, 600),
                            ("connect_timeout", 1, 600), ("timeout", 1, 600)):
        try:
            num = int(data.get(key, _SETTINGS[key]))
            if low <= num <= high:
                _SETTINGS[key] = num
        except (TypeError, ValueError):
            pass

    for key in ("check_certificate", "remote_time"):
        if key in data:
            _SETTINGS[key] = as_bool(data[key])

    for key in ("user_agent", "referer"):
        if key in data:
            _SETTINGS[key] = str(data[key] or "").strip()



def _add_uri(url, folder, gid):
    options = {
        "gid": gid,
        "dir": folder,
        "allow-overwrite": "true",
        "auto-file-renaming": "false",
        "split": str(_SETTINGS["connections_per_server"]),
        "max-connection-per-server": str(_SETTINGS["connections_per_server"]),
        "min-split-size": _SETTINGS["min_split_size"],
        "file-allocation": _SETTINGS["file_allocation"],
        "max-download-limit": _SETTINGS["max_download_limit"],
        "max-tries": str(_SETTINGS["max_tries"]),
        "retry-wait": str(_SETTINGS["retry_wait"]),
        "check-certificate": "true" if _SETTINGS["check_certificate"] else "false",
        "connect-timeout": str(_SETTINGS["connect_timeout"]),
        "timeout": str(_SETTINGS["timeout"]),
        "remote-time": "true" if _SETTINGS["remote_time"] else "false",
    }
    if _SETTINGS["user_agent"]:
        options["user-agent"] = _SETTINGS["user_agent"]
    if _SETTINGS["referer"]:
        options["referer"] = _SETTINGS["referer"]
    return _rpc("aria2.addUri", [[url], options], strict=True)


# ── Validation ───────────────────────────────────────────────────────

def _is_valid_url(url):
    if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 for c in url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme in ("http", "https") and bool(parsed.hostname)
                and (parsed.port is None or parsed.port > 0))
    except ValueError:
        return False


def _destination(raw):
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ValueError("Enter a destination folder.")
    return os.path.abspath(os.path.expanduser(raw.strip()))


def _task_input(data, *, editing=False):
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object.")
    folder = _destination(data.get("dest_folder"))
    raw_urls = data.get("urls")
    if not isinstance(raw_urls, str) or not raw_urls.strip():
        raise ValueError("Enter at least one download URL.")
    urls = list(dict.fromkeys(line.strip() for line in raw_urls.splitlines() if line.strip()))
    for number, line in enumerate(raw_urls.splitlines(), 1):
        if line.strip() and not _is_valid_url(line.strip()):
            raise ValueError(f"Line {number} must contain a valid HTTP or HTTPS URL.")
    start_time = data.get("start_time", "")
    start_now = start_time == "" if editing else data.get("start_now", False)
    if not isinstance(start_now, bool):
        raise ValueError("start_now must be true or false.")
    if start_now:
        return folder, urls, 0, 0, True
    if not isinstance(start_time, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", start_time):
        raise ValueError("Choose a start time in HH:MM format.")
    hour, minute = map(int, start_time.split(":"))
    return folder, urls, hour, minute, False


# ── Formatting ───────────────────────────────────────────────────────

def _format_speed(bps):
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.1f} KB/s"
    return f"{bps} B/s"


def _format_bytes(b):
    if b >= 1024 ** 3:
        return f"{b / 1024 ** 3:.1f} GB"
    if b >= 1024 ** 2:
        return f"{b / 1024 ** 2:.1f} MB"
    if b >= 1024:
        return f"{b / 1024:.1f} KB"
    return f"{b} B"


# ══════════════════════════════════════════════════════════════════════
#  PERSISTENCE
# ══════════════════════════════════════════════════════════════════════

def _save_tasks(*, omit_job=None, completed=None):
    global _task_save_failed
    with _file_lock, _cron_lock, _status_lock:
        tasks = []
        for job in scheduler.get_jobs():
            jid = job.id
            if jid == omit_job:
                continue
            info = job_status.get(jid, {})
            cron = job_cron_params.get(jid, {})
            tasks.append({
                "id": jid,
                "urls": job.args[0],
                "folder": job.args[1],
                "hour": cron.get("hour", 0),
                "minute": cron.get("minute", 0),
                "is_now": cron.get("is_now", False),
                "paused": job.next_run_time is None,
                "created_at": job.args[2],
                "failed_urls": info.get("failed", []),
                "failed_errors": info.get("errors", {}),
                "done": info.get("done", []),
                "dl_paused": info.get("dl_paused", False),
                "status": info.get("status", "waiting"),
                "active": info.get("active"),
                "pending_action": info.get("pending_action"),
                "retry_only": info.get("_retry_only", []),
            })
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(_DB_FILE)))
            with os.fdopen(fd, "w") as f:
                json.dump({"settings": _SETTINGS, "tasks": tasks,
                           "completed": _completed_jobs if completed is None else completed}, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, _DB_FILE)
            _task_save_failed = False
            return True
        except OSError as e:
            if not _task_save_failed:
                log.error("Failed to save tasks: %s", e)
            _task_save_failed = True
            return False
        finally:
            if tmp:
                with suppress(OSError):
                    os.unlink(tmp)


def _register_job(jid, urls, folder, created_at, hour, minute, is_now, paused=False):
    options = {"next_run_time": None} if paused or is_now else {}
    scheduler.add_job(
        id=jid, func=_queue_task, trigger="cron", hour=hour, minute=minute,
        args=[urls, folder, created_at, jid, uuid.uuid4().hex],
        replace_existing=True, **options,
    )
    job_cron_params[jid] = {"hour": hour, "minute": minute, "is_now": is_now}


class TaskFileError(Exception):
    pass


def _load_tasks():
    try:
        with open(_DB_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError as e:
        if not os.path.lexists(_DB_FILE):
            return
        raise TaskFileError(str(e)) from e
    except (OSError, ValueError, RecursionError) as e:
        raise TaskFileError(str(e)) from e

    if isinstance(data, dict):
        tasks = data.get("tasks")
        settings = data.get("settings", {})
        history = data.get("completed", [])
        if not isinstance(settings, dict):
            raise TaskFileError("expected settings to be an object")
        if not isinstance(history, list) or not all(isinstance(entry, dict) for entry in history):
            raise TaskFileError("expected completed history to be a list of objects")
    else:
        tasks = data
        settings = {}
        history = []

    if not isinstance(tasks, list):
        raise TaskFileError("expected a list of tasks")
    seen_ids = set()
    for index, t in enumerate(tasks, 1):
        try:
            if not isinstance(t, dict):
                raise ValueError("expected a task object")
            jid, urls, folder = t["id"], t["urls"], t["folder"]
            if not isinstance(jid, str) or not jid or not isinstance(folder, str) or not isinstance(urls, list):
                raise ValueError("invalid ID, URLs, or folder")
            if jid in seen_ids:
                raise ValueError("duplicate task ID")
            if not all(isinstance(url, str) for url in urls):
                raise ValueError("expected saved URLs to be strings")
            hour = int(t["hour"])
            minute = int(t["minute"])
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError(f"Invalid time {hour}:{minute:02d}")
            created_at = float(t.get("created_at", time.time()))

            active = t.get("active")
            if active is not None and (not isinstance(active, dict)
                                       or not isinstance(active.get("gid"), str) or not active["gid"]
                                       or active.get("url") not in urls):
                raise ValueError("invalid active download")
            pending_action = t.get("pending_action")
            if pending_action is not None and (
                not active or pending_action not in ("delete", "dl_pause", "dl_resume")
            ):
                raise ValueError("invalid pending download action")
            for key in ("done", "failed_urls", "retry_only"):
                values = t.get(key, [])
                if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
                    raise ValueError(f"expected {key} to be a list of URLs")
            errors = t.get("failed_errors", {})
            if not isinstance(errors, dict):
                raise ValueError("expected failed_errors to be an object")
        except (KeyError, ValueError, TypeError, OverflowError) as e:
            raise TaskFileError(f"invalid task #{index}: {e}") from e

        seen_ids.add(jid)
        is_now = bool(t.get("is_now"))
        with _cron_lock:
            _register_job(jid, urls, folder, created_at, hour, minute, is_now, t.get("paused"))
        done = [url for url in urls if url in t.get("done", [])]
        failed = t.get("failed_urls", [])
        retry_only = t.get("retry_only", [])
        dl_paused = bool(active and t.get("dl_paused"))
        saved_status = t.get("status")
        if (not active and not failed and urls and set(urls) <= set(done)
                and saved_status in ("finishing", "queued", "running", "paused", "recovering")):
            status = "finishing"
        elif active or saved_status in ("queued", "running", "recovering"):
            status = "queued"
        elif saved_status == "failed" or failed:
            status = "failed"
        elif saved_status is None and is_now and not t.get("paused"):
            status = "queued"
        else:
            status = "waiting"
        with _status_lock:
            job_status[jid] = {
                "is_now": is_now,
                "dl_paused": dl_paused,
                "status": status,
                "current_url": "",
                "current_file": "",
                "speed": "0 B/s",
                "progress": 0,
                "size": "",
                "done": done,
                "failed": [url for url in urls if url in failed],
                "errors": errors,
                "active": active,
                "pending_action": pending_action,
                "_retry_only": [url for url in urls if url in retry_only],
            }
    _apply_settings(settings)
    _completed_jobs.extend(history[-30:])
    log.info("Loaded %d task(s) from %s.", len(tasks), _DB_FILE)


# ══════════════════════════════════════════════════════════════════════
#  DOWNLOAD WORKER
# ══════════════════════════════════════════════════════════════════════

def _wait_for_gid(gid, job_id, url):
    """Poll aria2.tellStatus until the download finishes or fails.

    Returns (outcome, error) where outcome is:
      "done"   – aria2 reported completion
      "failed" – genuine failure; error holds aria2's message
      "unconfirmed" – keep the GID so the next attempt can check it again
      "gone"   – job was deleted or the app is shutting down
    Detects stalls.
    """
    last_completed = -1
    stall_start = None
    outage_start = None

    delay = 0
    while not _shutdown_flag.wait(delay):
        delay = 0.5
        with _supervisor_lock:
            with _status_lock:
                st = job_status.get(job_id)
                if st is None:
                    return "gone", ""
                if st.get("pending_action"):
                    stall_start = outage_start = None
                    continue
            try:
                result = _rpc("aria2.tellStatus", [gid], strict=True)
                if not isinstance(result, dict) or result.get("status") not in (
                    "active", "waiting", "paused", "complete", "error", "removed"
                ):
                    raise RPCUnavailable("Unexpected download status")
            except RPCRejected as e:
                if "is not found" in str(e).lower():
                    return "failed", "aria2 no longer knows this download ID."
                return "unconfirmed", f"aria2 could not inspect this download: {e}"
            except RPCUnavailable:
                now = time.monotonic()
                if outage_start is None:
                    outage_start = now
                with _status_lock:
                    st.update(status="recovering", speed="0 B/s")
                if now - outage_start >= _RPC_RECOVERY_SECONDS:
                    return "unconfirmed", "Lost contact with aria2; download status could not be confirmed."
                delay = 1
                continue

            if outage_start is not None:
                outage_start = stall_start = None
            status = result["status"]
            if status == "complete":
                return "done", ""
            if status == "error":
                return "failed", result.get("errorMessage") or "aria2 reported an error"
            if status == "removed":
                return "failed", "Download was removed in aria2"

            total = int(result.get("totalLength") or 0)
            completed = int(result.get("completedLength") or 0)
            speed = int(result.get("downloadSpeed") or 0)
            files = result.get("files", [{}])
            filename = os.path.basename(files[0].get("path", url)) if files else url
            percent = round((completed / total) * 100, 1) if total > 0 else 0

            if status != "active" or completed != last_completed:
                stall_start = None
                last_completed = completed
            elif stall_start is None:
                stall_start = time.monotonic()
            elif time.monotonic() - stall_start > _DOWNLOAD_STALL_SECONDS:
                if _rpc("aria2.remove", [gid]):
                    return "failed", "Download stalled"
                return "unconfirmed", "Download stalled and could not be stopped."

            paused = status == "paused"
            with _status_lock:
                st.update(status="paused" if paused else "running", dl_paused=paused,
                          current_url=url, current_file=filename,
                          speed="0 B/s" if paused else _format_speed(speed), progress=percent,
                          size=f"{_format_bytes(completed)} / {_format_bytes(total)}" if total > 0 else "Unknown size")
            if paused:
                delay = 0.8

    return "gone", ""


def _run_job(job_id, urls, folder):
    with _status_lock:
        st = job_status.get(job_id)
        if st is None:
            return
        active = st.get("active")
        only = set(st.get("_retry_only", []))
        done = set(st["done"])
        pending = list(dict.fromkeys(url for url in urls if url not in done and (not only or url in only)))
        if active:
            pending = [active["url"]] + [url for url in pending if url != active["url"]]
    try:
        for url in pending:
            if _shutdown_flag.is_set():
                return
            outcome, error = _download_link(job_id, url, folder)
            if outcome == "gone":
                return
            while not _record_download_result(job_id, url, outcome, error):
                if _shutdown_flag.wait(1):
                    return
            if outcome == "unconfirmed":
                _finish_job(job_id, folder, pending, "Check the download before retrying.")
                return
    except Exception:
        log.exception("Download worker failed for task %s", job_id)
        _finish_job(job_id, folder, pending, "Download worker failed; check the service logs.")
    else:
        _finish_job(job_id, folder)


def _record_download_result(job_id, url, outcome, error):
    with _supervisor_lock:
        with _status_lock:
            st = job_status.get(job_id)
            if st is None or _shutdown_flag.is_set():
                return True
            if st.get("pending_action"):
                return False
            previous = st.copy()
            st["failed"] = [item for item in st["failed"] if item != url]
            st["errors"] = st["errors"].copy()
            if outcome != "unconfirmed":
                st.update(active=None, dl_paused=False)
            if outcome == "done":
                st["done"] = list(dict.fromkeys([*st["done"], url]))
                st["errors"].pop(url, None)
            else:
                st["failed"].append(url)
                st["errors"][url] = error
        if not _save_tasks():
            with _status_lock:
                job_status[job_id] = previous
            return False
        if _owns_aria2 and previous.get("active") and outcome != "unconfirmed":
            _forget_managed_download(previous["active"]["gid"])
        return True


def _download_link(job_id, url, folder):
    with _supervisor_lock:
        with _status_lock:
            st = job_status.get(job_id)
            if st is None or _shutdown_flag.is_set():
                return "gone", ""
            active = st.get("active")
            paused = st.get("dl_paused")
        if active:
            gid = active["gid"]
            if paused:
                _rpc("aria2.forcePause", [gid])
        else:
            if not _is_valid_url(url):
                return "failed", "Invalid URL"
            try:
                folder = _destination(folder)
                os.makedirs(folder, exist_ok=True)
            except (OSError, ValueError) as e:
                return "failed", f"Cannot use destination: {e}"
            gid = uuid.uuid4().hex[:16]
            with _status_lock:
                st["active"] = {"gid": gid, "url": url}
            if not _save_tasks():
                with _status_lock:
                    st.update(active=None, status="queued")
                return "gone", ""
            try:
                _add_uri(url, folder, gid)
                if _owns_aria2:
                    _rpc("aria2.saveSession")
            except RPCRejected as e:
                return "failed", f"aria2 rejected the download: {e}"
            except RPCNotConnected:
                with _status_lock:
                    st.update(active=None, status="queued", retry_after=time.monotonic() + 5)
                _save_tasks()
                return "gone", ""
            except RPCUnavailable:
                # The request may have reached aria2 before the response was lost.
                # Check the same GID before submitting any new download.
                pass
    return _wait_for_gid(gid, job_id, url)


def _forget_managed_download(gid):
    # The managed session includes errors by default; leave retry decisions to
    # the task queue once it has durably recorded the result.
    with suppress(RPCRejected, RPCUnavailable):
        _rpc("aria2.removeDownloadResult", [gid], strict=True)
    _rpc("aria2.saveSession")


def _finish_job(job_id, folder, pending=(), error=""):
    with _supervisor_lock:
        job = scheduler.get_job(job_id)
        with _status_lock:
            st = job_status.get(job_id)
            if job is None or st is None or st.get("pending_action") or _shutdown_flag.is_set():
                return
            for url in pending:
                if url not in st["done"] and url not in st["failed"]:
                    st["failed"].append(url)
                    st["errors"][url] = error
            st.update(current_url="", current_file="", speed="0 B/s", progress=0, size="")
            finished = not st["failed"] and not st.get("active") and set(job.args[0]) <= set(st["done"])
            if st["failed"] or st.get("active"):
                st.update(status="failed", _retry_only=[])
            elif finished:
                st["status"] = "finishing"
                completed = [*_completed_jobs[-29:],
                             {"folder": folder, "files": len(st["done"]), "finished_at": time.time()}]
            else:
                st.update(status="queued" if st["is_now"] else "waiting", _retry_only=[])
        if finished:
            if _save_tasks(omit_job=job_id, completed=completed):
                _completed_jobs[:] = completed
                _drop_job(job_id)
        else:
            _save_tasks()


def _drop_job(job_id):
    with _cron_lock:
        scheduler.remove_job(job_id)
        job_cron_params.pop(job_id)
    with _status_lock:
        job_status.pop(job_id)


# ── Supervisor ───────────────────────────────────────────────────────

def _download_supervisor():
    while not _shutdown_flag.wait(1.0):
        _start_aria2_daemon()
        _dispatch_queue()


def _dispatch_queue():
    global _worker
    with _supervisor_lock:
        if _task_save_failed and not _save_tasks():
            return
        for job in scheduler.get_jobs():
            st = job_status[job.id]
            if st.get("pending_action"):
                _settle_download_action(job.id, st)
            elif st["status"] == "finishing":
                _finish_job(job.id, job.args[1])

        if not (_worker and _worker.is_alive()):
            with _status_lock:
                # A pending command owns its GID and must settle before a new batch starts.
                if _task_save_failed or any(st.get("pending_action") for st in job_status.values()):
                    return
                queued = [job for job in scheduler.get_jobs() if job_status[job.id]["status"] == "queued"]
                if queued:
                    job = min(queued, key=lambda j: (not job_status[j.id].get("active"), j.args[2]))
                    if job_status[job.id].get("retry_after", 0) > time.monotonic():
                        return
                    job_status[job.id]["status"] = "running"
                    _worker = threading.Thread(target=_run_job, args=(job.id, *job.args[:2]), daemon=True)
                    _worker.start()


def _queue_task(urls, folder, created_at, jid, generation):
    with _supervisor_lock:
        job = scheduler.get_job(jid)
        if job and job.args[4] == generation and job.next_run_time is not None:
            with _status_lock:
                st = job_status.get(jid)
                if not st or st["status"] not in ("waiting", "failed"):
                    return
                st["status"] = "queued"
            _save_tasks()


# ══════════════════════════════════════════════════════════════════════
#  GRACEFUL SHUTDOWN
# ══════════════════════════════════════════════════════════════════════

def _shutdown():
    log.info("Shutting down …")
    _shutdown_flag.set()
    if _worker:
        _worker.join(timeout=6)
    if _aria2_process and _aria2_process.poll() is None:
        _aria2_process.terminate()
        try:
            _aria2_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            _aria2_process.kill()
            _aria2_process.wait()
    # Clean up temp config
    if _aria2_conf_path and os.path.exists(_aria2_conf_path):
        try:
            os.unlink(_aria2_conf_path)
        except OSError:
            pass
    log.info("Shutdown complete.")


# ══════════════════════════════════════════════════════════════════════
#  ROUTES
# ══════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    return render_template("index.html")


def _is_local_host(host):
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _serialize_change(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        with _supervisor_lock:
            return view(*args, **kwargs)
    return wrapped


@app.route("/health")
def health():
    ready = bool(_aria2_version())
    return jsonify(aria2_rpc=ready), 200 if ready else 503


@app.route("/settings", methods=["GET", "POST"])
@_serialize_change
def settings():
    if request.method == "GET":
        return jsonify({"settings": _SETTINGS})
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(status="error", message="Expected a JSON settings object."), 400
    previous = _SETTINGS.copy()
    _apply_settings(data)
    if not _save_tasks():
        _SETTINGS.update(previous)
        return jsonify(status="error", message="Could not save settings."), 503
    return jsonify({"status": "ok", "settings": _SETTINGS})


@app.route("/autocomplete")
def autocomplete():
    term = os.path.expanduser(request.args.get("term", ""))
    exists = os.path.isdir(term)
    dirname = os.path.dirname(term) or (os.sep if term.startswith(os.sep) else ".")
    prefix = os.path.basename(term)
    paths = []
    if os.path.isdir(dirname):
        try:
            # scandir avoids a stat() per entry; filter first so we only sort
            # the handful of matches instead of the whole (media) directory.
            with os.scandir(dirname) as entries:
                for entry in entries:
                    if entry.name.startswith(prefix) and entry.is_dir():
                        paths.append(entry.path + os.sep)
        except PermissionError:
            pass
        except OSError as e:
            log.warning("autocomplete error: %s", e)
    paths.sort()
    return jsonify({"paths": paths[:12], "exists": exists})


@app.route("/create_path", methods=["POST"])
def create_path():
    try:
        data = request.get_json(silent=True)
        path = _destination(data.get("path") if isinstance(data, dict) else None)
        os.makedirs(path, exist_ok=True)
        return jsonify({"status": "ok"})
    except PermissionError:
        return jsonify({"status": "error", "message": "Permission denied"}), 403
    except (OSError, ValueError) as e:
        return jsonify({"status": "error", "message": str(e)}), 400




@app.route("/schedule", methods=["POST"])
@_serialize_change
def schedule():
    try:
        folder, urls, hour, minute, start_now = _task_input(request.get_json(silent=True))
    except ValueError as e:
        return jsonify(status="error", message=str(e)), 400
    created_at = time.time()
    job_id = f"job_{int(created_at)}_{uuid.uuid4().hex[:8]}"

    with _cron_lock:
        _register_job(job_id, urls, folder, created_at, hour, minute, start_now)
    with _status_lock:
        job_status[job_id] = {
            "is_now": start_now,
            "dl_paused": False,
            "status": "queued" if start_now else "waiting",
            "current_url": "", "current_file": "",
            "speed": "0 B/s", "progress": 0, "size": "",
            "done": [], "failed": [], "errors": {},
        }

    if not _save_tasks():
        with _cron_lock:
            scheduler.remove_job(job_id)
            job_cron_params.pop(job_id)
        with _status_lock:
            job_status.pop(job_id)
        return jsonify(status="error", message="Could not save the task."), 503
    return jsonify({"status": "ok", "id": job_id})


@app.route("/edit/<jid>", methods=["POST"])
@_serialize_change
def edit_job(jid):
    try:
        folder, urls, hour, minute, is_now = _task_input(request.get_json(silent=True), editing=True)
    except ValueError as e:
        return jsonify(status="error", message=str(e)), 400

    old_job = scheduler.get_job(jid)
    if not old_job:
        return jsonify({"status": "error", "message": "Job not found"}), 404

    with _status_lock:
        old_status = job_status[jid]
        if old_status["status"] in ("running", "paused", "recovering", "finishing") or old_status.get("active"):
            return jsonify(status="error", message="This task still has an active download."), 409
    previous = job_cron_params[jid]
    paused = old_job.next_run_time is None and not previous["is_now"]
    with _cron_lock:
        _register_job(jid, urls, folder, old_job.args[2], hour, minute, is_now, paused)
    with _status_lock:
        same_folder = folder == old_job.args[1]
        done = [url for url in old_status["done"] if url in urls] if same_folder else []
        failed = [url for url in old_status["failed"] if url in urls] if same_folder else []
        job_status[jid] = {
            "is_now": is_now,
            "dl_paused": False,
            "status": "queued" if is_now else ("failed" if failed else "waiting"),
            "current_url": "", "current_file": "",
            "speed": "0 B/s", "progress": 0, "size": "",
            "done": done, "failed": failed,
            "errors": {url: old_status["errors"][url] for url in failed if url in old_status["errors"]},
        }

    if not _save_tasks():
        with _cron_lock:
            _register_job(jid, *old_job.args[:3], previous["hour"], previous["minute"], previous["is_now"], paused)
        with _status_lock:
            job_status[jid] = old_status
        return jsonify(status="error", message="Could not save the edit."), 503
    return jsonify({"status": "ok"})


@app.route("/jobs")
@_serialize_change
def list_jobs():
    jobs = []
    for j in scheduler.get_jobs():
        jid = j.id
        with _cron_lock:
            cron = job_cron_params.get(jid, {"hour": 0, "minute": 0, "is_now": False})
        with _status_lock:
            s = job_status.get(jid, {}).copy()

        time_str = "NOW" if cron.get("is_now") else f"{int(cron.get('hour', 0)):02d}:{int(cron.get('minute', 0)):02d}"

        jobs.append({
            "id": jid,
            "time": time_str,
            "folder": j.args[1],
            "urls": j.args[0],
            "url_total": len(j.args[0]),
            "done_count": len(s.get("done", [])),
            "current_url": s.get("current_url", ""),
            "current_file": s.get("current_file", ""),
            "speed": s.get("speed", "0 B/s"),
            "progress": s.get("progress", 0),
            "size": s.get("size", ""),
            "failed_urls": s.get("failed", []),
            "failed_errors": s.get("errors", {}),
            "status": s.get("status", "waiting"),
            "has_active_download": bool(s.get("active")),
            "pending_action": s.get("pending_action"),
            "created_at": j.args[2],
            "sched_paused": j.next_run_time is None and not cron.get("is_now"),
            "next_run_at": j.next_run_time.isoformat() if j.next_run_time else None,
            "schedule_timezone": str(j.trigger.timezone),
        })
    jobs.sort(key=lambda x: x["created_at"])
    return jsonify(jobs), 200, {
        "X-Task-Save-Failed": str(_task_save_failed).lower(),
    }


@app.route("/completed")
@_serialize_change
def completed_jobs():
    return jsonify(list(reversed(_completed_jobs)))


@app.route("/control/<action>/<jid>", methods=["POST"])
@_serialize_change
def control_job(action, jid):
    known = {"delete", "pause", "dl_pause", "dl_resume", "start_now", "retry", "retry_failed", "retry_url"}
    if action not in known:
        return jsonify({"status": "error", "message": f"Unknown action: {action}"}), 400

    job = scheduler.get_job(jid)
    with _status_lock:
        st = job_status.get(jid)
        if not job or st is None:
            return jsonify(status="error", message="Task not found."), 404
        active = st.get("active")
        status = st["status"]
        previous_state = st.copy()
    cron = job_cron_params[jid]
    was_paused = job.next_run_time is None
    pending_action = st.get("pending_action")
    if pending_action and pending_action != action:
        return jsonify(status="error", message="Another download action is still pending."), 409
    if (action == "delete" and active) or action in ("dl_pause", "dl_resume"):
        if not active or (not pending_action and action != "delete"
                          and status not in ("running", "paused", "recovering")):
            return jsonify(status="error", message="This task has no active download."), 409
        if not pending_action:
            with _status_lock:
                st["pending_action"] = action
            if not _save_tasks():
                with _status_lock:
                    st["pending_action"] = None
                return jsonify(status="error", message="The action could not be saved to disk."), 503
        if _settle_download_action(jid, st):
            return jsonify(status="ok")
        return jsonify(status="pending", message="Action saved. Waiting for aria2 or task storage."), 202

    if action == "delete":
        if not _save_tasks(omit_job=jid):
            return jsonify(status="error", message="The action could not be saved to disk."), 503
        _drop_job(jid)
        return jsonify(status="ok")

    try:
        if action == "pause":
            if cron["is_now"]:
                raise ValueError("This task has no daily schedule to pause.")
            if job.next_run_time is not None:
                scheduler.pause_job(jid)
            else:
                scheduler.resume_job(jid)
        else:
            if status not in ("waiting", "failed"):
                raise ValueError("This task is already queued or downloading.")
            only = []
            if action in ("retry", "retry_failed", "retry_url"):
                only = list(st["failed"])
                if action == "retry_url":
                    data = request.get_json(silent=True)
                    url = data.get("url") if isinstance(data, dict) else None
                    if url not in only:
                        raise ValueError("This link is not marked as failed.")
                    only = [url]
                if not only:
                    raise ValueError("This task has no failed links.")
            with _status_lock:
                st.update(status="queued", _retry_only=only)
    except ValueError as e:
        return jsonify(status="error", message=str(e)), 409
    if not _save_tasks():
        if action == "pause":
            with _cron_lock:
                _register_job(jid, *job.args[:3], cron["hour"], cron["minute"], cron["is_now"], was_paused)
        with _status_lock:
            job_status[jid] = previous_state
        return jsonify(status="error", message="The action could not be saved to disk."), 503
    return jsonify(status="ok")


def _download_status(gid):
    try:
        result = _rpc("aria2.tellStatus", [gid], strict=True)
    except RPCRejected as e:
        if "is not found" in str(e).lower():
            return "removed"
        raise
    status = result.get("status") if isinstance(result, dict) else None
    if status not in ("active", "waiting", "paused", "complete", "error", "removed"):
        raise RPCUnavailable("Unexpected download status")
    return status


def _settle_download_action(jid, st):
    """Replay a saved intent against the same GID. Caller holds the supervisor lock."""
    action = st["pending_action"]
    gid = st["active"]["gid"]
    terminal = ("complete", "error", "removed")
    method, expected = {
        "delete": ("aria2.forceRemove", terminal),
        "dl_pause": ("aria2.forcePause", (*terminal, "paused")),
        "dl_resume": ("aria2.unpause", (*terminal, "active", "waiting")),
    }[action]
    try:
        status = _download_status(gid)
        if status not in expected:
            try:
                _rpc(method, [gid], strict=True)
            except (RPCUnavailable, RPCRejected):
                # The command may have succeeded even though its response was lost.
                pass
            status = _download_status(gid)
            if status not in expected:
                return False
        if _owns_aria2:
            if action == "delete":
                with suppress(RPCRejected, RPCUnavailable):
                    _rpc("aria2.removeDownloadResult", [gid], strict=True)
            _rpc("aria2.saveSession", strict=True)
    except (RPCUnavailable, RPCRejected):
        return False

    if action == "delete":
        if not _save_tasks(omit_job=jid):
            return False
        _drop_job(jid)
        return True

    with _status_lock:
        previous = st.copy()
        st.update(pending_action=None, dl_paused=status == "paused")
        if st["status"] in ("running", "paused", "recovering"):
            st["status"] = "paused" if st["dl_paused"] else "running"
    if _save_tasks():
        return True
    with _status_lock:
        st.update(previous)
    return False


# ══════════════════════════════════════════════════════════════════════
#  ENTRY POINT
# ══════════════════════════════════════════════════════════════════════

def _parse_args():
    parser = argparse.ArgumentParser(description="Aria2 Scheduler Web UI")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"),
                        help="Listen address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=os.environ.get("PORT", "5000"),
                        help="Listen port (default: 5000)")
    parser.add_argument("--rpc-url", help="Override the configured aria2 RPC URL")
    parser.add_argument("--rpc-secret", help="Override the configured aria2 RPC secret")
    parser.add_argument("--debug", action="store_true", default=False,
                        help="Enable debug mode")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    return args


def main():
    global _ARIA2_RPC, _ARIA2_SECRET, _owns_aria2
    args = _parse_args()

    log_level = logging.DEBUG if args.debug else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    if args.rpc_url is not None:
        _ARIA2_RPC = args.rpc_url
    if args.rpc_secret is not None:
        _ARIA2_SECRET = args.rpc_secret
    parsed = urlsplit(_ARIA2_RPC)
    local_rpc = (parsed.scheme == "http" and _is_local_host(parsed.hostname or "")
                 and parsed.port == _ARIA2_PORT and parsed.path == "/jsonrpc")
    if _ARIA2_MODE not in ("auto", "managed", "external"):
        raise SystemExit("ARIA2_MODE must be auto, managed or external.")
    if _ARIA2_MODE == "managed" and not local_rpc:
        raise SystemExit("Managed aria2 requires a loopback RPC URL matching ARIA2_PORT.")
    signal.signal(signal.SIGTERM, lambda sig, frame: sys.exit(0))
    signal.signal(signal.SIGINT, lambda sig, frame: sys.exit(0))
    try:
        scheduler.init_app(app)
        scheduler.start(paused=True)
        try:
            _load_tasks()
        except TaskFileError as e:
            scheduler.shutdown()
            raise SystemExit(f"Cannot load task file {_DB_FILE}: {e}. Restore or repair it before restarting.") from None
        _owns_aria2 = _ARIA2_MODE == "managed" or (_ARIA2_MODE == "auto" and local_rpc and not _aria2_version())
        if _owns_aria2:
            if not _ARIA2_SECRET:
                _ARIA2_SECRET = uuid.uuid4().hex
            _start_aria2_daemon()
        scheduler.resume()
        threading.Thread(target=_download_supervisor, daemon=True).start()
        try:
            import waitress
        except ImportError:
            log.warning("waitress not installed — using Flask dev server")
            app.run(host=args.host, port=args.port, debug=args.debug, use_reloader=False)
        else:
            log.info("Starting with waitress on %s:%d", args.host, args.port)
            waitress.serve(app, host=args.host, port=args.port, threads=8)
    finally:
        _shutdown()


if __name__ == "__main__":
    main()
