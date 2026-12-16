#!/usr/bin/env bash
#
# aria2-webui setup script
#
# Installs the web UI, its Python dependencies and a system service.
# If no aria2 RPC server is available, the app manages its own built-in
# aria2c daemon (see _start_aria2_daemon in aria2-webui.py).
#
set -euo pipefail

APP_NAME="aria2-webui"
APP_DIR="/opt/${APP_NAME}"
SERVICE_NAME="${APP_NAME}"
DEFAULT_RPC_URL="http://localhost:6800/jsonrpc"
DEFAULT_HOST="127.0.0.1"
DEFAULT_PORT=5000

NONINTERACTIVE=0
RECONFIGURE=0
UNINSTALL=0
HOST_ARG=""
PORT_ARG=""
RPC_URL_ARG=""
SECRET_ARG=""
SECRET_ARG_SET=0
PYTHON_BIN=""
NEW_RUNTIME=""
BACKUP_DIR=""
UPGRADE_COMMITTED=0
RESTART_PREVIOUS=0
ROLLBACK_ARMED=0
REQUIRED_FILES=(aria2-webui.py requirements.txt templates/index.html static/app.css static/app.js)
APP_FILES=("${REQUIRED_FILES[@]}" .env.example LICENSE)
INSTALL_FILES=("${APP_FILES[@]}" .env .python-bin)

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
ORIG_ARGS=("$@")

# ── Output helpers ─────────────────────────────────────────────────

info() { printf '\033[1;34m[%s]\033[0m %s\n' "$APP_NAME" "$*"; }
ok()   { printf '\033[1;32m[ ok ]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[warn]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[FAIL]\033[0m %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<EOF
Usage: $0 [options]

Installs ${APP_NAME} to ${APP_DIR} and runs it as a background service.

Options:
  --non-interactive   Ask no questions (defaults / existing config are used)
  --reconfigure       Ask setup questions again instead of keeping existing settings
  --host HOST         Bind address for the web UI (default: ${DEFAULT_HOST})
  --port PORT         Port for the web UI (default: ${DEFAULT_PORT})
  --rpc-url URL       Existing aria2 JSON-RPC endpoint
  --rpc-secret SECRET Secret token for that existing RPC endpoint
  --uninstall         Stop the service and remove app files; keep config and data
  -h, --help          Show this help

Supported distros: Debian/Ubuntu (apt), Arch (pacman), Fedora/RHEL (dnf),
OpenWrt (opkg).
EOF
  exit 0
}

# ── Argument parsing ───────────────────────────────────────────────

parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --non-interactive) NONINTERACTIVE=1; shift ;;
      --reconfigure)     RECONFIGURE=1; shift ;;
      --host)            HOST_ARG="${2:?--host requires a value}"; shift 2 ;;
      --port)            PORT_ARG="${2:?--port requires a value}"; shift 2 ;;
      --rpc-url)         RPC_URL_ARG="${2:?--rpc-url requires a value}"; shift 2 ;;
      --rpc-secret)
        [ "$#" -ge 2 ] || fail "--rpc-secret requires a value."
        SECRET_ARG="$2"; SECRET_ARG_SET=1; shift 2 ;;
      --uninstall)       UNINSTALL=1; shift ;;
      -h|--help)         usage ;;
      *) fail "Unknown option: $1 (see --help)" ;;
    esac
  done
  if [ "$RECONFIGURE" = 1 ] && { [ "$NONINTERACTIVE" = 1 ] || [ ! -t 0 ]; }; then
    fail "--reconfigure requires an interactive terminal."
  fi
  [ -t 0 ] || NONINTERACTIVE=1
}

# ── Privilege check (re-run with sudo when needed) ─────────────────

require_root() {
  if [ "$(id -u)" -ne 0 ]; then
    if command -v sudo >/dev/null 2>&1; then
      info "Re-running with sudo…"
      exec sudo -E bash "$SCRIPT_DIR/$(basename "$0")" "${ORIG_ARGS[@]}"
    fi
    fail "Please run as root, e.g. 'sudo bash $0'."
  fi
}

# ── Distro detection ───────────────────────────────────────────────

DISTRO=""

detect_distro() {
  local id like
  # shellcheck disable=SC1091
  . /etc/os-release 2>/dev/null || fail "Cannot detect the OS (/etc/os-release is missing)."
  id="${ID:-}"
  case "$id" in
    debian|ubuntu|raspbian|linuxmint|pop|elementary) DISTRO="apt"; return ;;
    arch|manjaro|endeavouros|garuda)                 DISTRO="pacman"; return ;;
    fedora|rhel|centos|rocky|almalinux|ol)            DISTRO="dnf"; return ;;
    openwrt)                                          DISTRO="opkg"; return ;;
  esac
  for like in ${ID_LIKE:-}; do
    case "$like" in
      debian|ubuntu) DISTRO="apt"; return ;;
      arch)          DISTRO="pacman"; return ;;
      fedora|rhel)   DISTRO="dnf"; return ;;
    esac
  done
  fail "Unsupported distro '${id:-unknown}'. Supported: Debian/Ubuntu, Arch, Fedora, OpenWrt."
}

# ── Small helpers ──────────────────────────────────────────────────

ask_yes() {  # ask_yes "prompt" [y|n] → 0 if yes
  local prompt="$1" default="${2:-n}" ans
  case "$default" in
    y|Y) prompt="$prompt [Y/n]"; default=y ;;
    *)   prompt="$prompt [y/N]"; default=n ;;
  esac
  while true; do
    printf '%s ' "$prompt"
    read -r ans || return 1
    ans="${ans:-$default}"
    case "$ans" in
      y|Y|yes|YES) return 0 ;;
      n|N|no|NO)   return 1 ;;
    esac
    printf '%s\n' "Please answer 'y' or 'n'."
  done
}

ask_str() {     # ask_str "prompt" "default" → value on stdout
  local prompt="$1" default="$2" ans
  if [ -n "$default" ]; then prompt="$prompt [$default]"; fi
  printf '%s: ' "$prompt" >&2
  read -r ans || true
  printf '%s\n' "${ans:-$default}"
}

gen_secret() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex 16
  else
    head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n'
  fi
}

detect_rpc() {  # detect_rpc URL → echo none|open|secret
  local url="$1" resp code
  resp="$(curl -m 4 -s -X POST "$url" \
          -H 'Content-Type: application/json' \
          --data '{"jsonrpc":"2.0","id":"probe","method":"aria2.getVersion","params":[]}' \
          2>/dev/null || true)"
  [ -z "$resp" ] && { echo "none"; return; }
  # Not a JSON-RPC response at all (wrong server / proxy / HTML page)
  printf '%s' "$resp" | grep -q '"jsonrpc"' || { echo "none"; return; }
  code="$(printf '%s' "$resp" | sed -n 's/.*"code"[[:space:]]*:[[:space:]]*\([0-9]*\).*/\1/p' | head -n1)"
  # aria2 replies with code 1 when the secret token is required
  if [ "$code" = "1" ]; then echo "secret"; else echo "open"; fi
}

env_get() {     # env_get KEY .env → value
  sed -n "s/^[[:space:]]*${1}[[:space:]]*=[[:space:]]*//p" "$2" \
    | sed -n "1{s/[[:space:]]*$//; s/^\"//; s/\"$//; s/^'//; s/'$//; p;}"
}

# ── Package installation ───────────────────────────────────────────

install_packages() {
  if [ "${PACKAGES_INSTALLED:-0}" = 1 ]; then return 0; fi
  case "$DISTRO" in
    apt)
      info "Installing aria2, Python and curl (apt)…"
      apt-get update -qq
      apt-get install -y aria2 python3 python3-venv python3-pip curl
      ;;
    pacman)
      info "Installing aria2, Python and curl (pacman)…"
      pacman -S --noconfirm --needed aria2 python python-pip curl
      ;;
    dnf)
      info "Installing aria2, Python and curl (dnf)…"
      dnf install -y aria2 python3 python3-pip curl
      ;;
    opkg)
      info "Installing Python and curl (opkg)…"
      opkg update
      opkg install python3 curl \
        || warn "Failed to install python3/curl via opkg — continuing anyway."
      info "Installing aria2 (opkg)…"
      opkg install aria2 \
        || warn "aria2 not found in opkg feeds — the app can still use an external RPC server."
      info "Installing python3-pip (opkg)…"
      opkg install python3-pip \
        || warn "python3-pip unavailable — will use pip/venv fallbacks if present."
      ;;
  esac
  command -v aria2c >/dev/null 2>&1 \
    || warn "aria2c not found after install — the app can only use an external RPC server."
  PACKAGES_INSTALLED=1
}

# ── Application install + Python deps ──────────────────────────────

install_deps() {
  local reqs="$SCRIPT_DIR/requirements.txt" previous="$APP_DIR/venv/bin/python3"
  if [ -f "$APP_DIR/.python-bin" ]; then
    previous="$(cat "$APP_DIR/.python-bin")"
  elif [ ! -x "$previous" ]; then
    previous="$(command -v python3)"
  fi
  if cmp -s "$reqs" "$APP_DIR/requirements.txt" && python_ready "$previous"; then
    ok "Reusing installed Python dependencies."
    PYTHON_BIN="$previous"
    return
  fi

  NEW_RUNTIME="$(mktemp -d "$APP_DIR/venv.XXXXXX")"
  info "Preparing Python dependencies before restarting the service…"
  if (umask 022; python3 -m venv "$NEW_RUNTIME"); then
    finish_venv "$reqs"
    return
  fi
  if [ "$DISTRO" != "opkg" ] && [ "${PACKAGES_INSTALLED:-0}" = 0 ]; then
    install_packages
    if (umask 022; python3 -m venv "$NEW_RUNTIME"); then
      finish_venv "$reqs"
      return
    fi
  fi
  if [ -f "$SERVICE_PATH" ]; then
    fail "Could not prepare an isolated Python environment. Install your distro's Python venv support, then rerun setup. The current service was left running."
  fi
  warn "python3-venv unavailable — installing dependencies system-wide."
  PYTHON_BIN="$(command -v python3 || true)"
  [ -n "$PYTHON_BIN" ] || fail "python3 is not installed."
  "$PYTHON_BIN" -m pip install -r "$reqs" \
    || "$PYTHON_BIN" -m pip install --break-system-packages -r "$reqs" \
    || fail "Failed to install Python dependencies."
  python_ready "$PYTHON_BIN" || fail "Could not load the installed Python dependencies."
}

finish_venv() {
  chmod 755 "$NEW_RUNTIME"
  PYTHON_BIN="$NEW_RUNTIME/bin/python3"
  (umask 022; "$PYTHON_BIN" -m pip install -r "$1") || fail "Could not prepare Python dependencies."
  python_ready "$PYTHON_BIN" || fail "Could not load the installed Python dependencies."
}

python_ready() {
  [ -x "$1" ] && "$1" -B -c 'import flask, flask_apscheduler, requests, waitress' >/dev/null 2>&1
}

install_app_files() {
  local file
  for file in "${APP_FILES[@]}"; do
    if [ -f "$SCRIPT_DIR/$file" ] && [ "$SCRIPT_DIR" != "$APP_DIR" ]; then
      mkdir -p "$(dirname "$APP_DIR/$file")"
      install -m 644 "$SCRIPT_DIR/$file" "$APP_DIR/$file"
    fi
  done
  printf '%s\n' "$PYTHON_BIN" > "$APP_DIR/.python-bin"
}

# ── Configuration decision ─────────────────────────────────────────

CONFIG_HOST="" CONFIG_PORT="" CONFIG_RPC="" CONFIG_SECRET="" MODE="managed"

decide_config() {
  local prior_host prior_port prior_rpc prior_secret prior_rpc_port prior_db prior_stall prior_mode
  local detected default_ons expose_default
  prior_host=""; prior_port=""; prior_rpc=""; prior_secret=""
  prior_rpc_port=""; prior_db=""; prior_stall=""
  prior_mode=""
  KEEP_CONFIG=0
  if [ -f "$APP_DIR/.env" ]; then
    prior_rpc="$(env_get ARIA2_RPC "$APP_DIR/.env")"
    prior_secret="$(env_get ARIA2_SECRET "$APP_DIR/.env")"
    prior_host="$(env_get HOST "$APP_DIR/.env")"
    prior_port="$(env_get PORT "$APP_DIR/.env")"
    # Keep these from the existing config instead of resetting them on upgrade.
    prior_rpc_port="$(env_get ARIA2_PORT "$APP_DIR/.env")"
    prior_db="$(env_get DB_FILE "$APP_DIR/.env")"
    prior_stall="$(env_get DOWNLOAD_STALL_SECONDS "$APP_DIR/.env")"
    prior_mode="$(env_get ARIA2_MODE "$APP_DIR/.env")"
  fi
  if [ "$RECONFIGURE" = 0 ] && { [ -f "$APP_DIR/.env" ] || [ -f "$APP_DIR/aria2-webui.py" ]; }; then
    KEEP_CONFIG=1
  fi

  CONFIG_HOST="${HOST_ARG:-${prior_host:-$DEFAULT_HOST}}"
  CONFIG_PORT="${PORT_ARG:-${prior_port:-$DEFAULT_PORT}}"
  [[ "$CONFIG_PORT" =~ ^[0-9]{1,5}$ ]] && (( 10#$CONFIG_PORT >= 1 && 10#$CONFIG_PORT <= 65535 )) \
    || fail "Port must be between 1 and 65535."
  CONFIG_PORT="$((10#$CONFIG_PORT))"
  CONFIG_RPC_PORT="${prior_rpc_port:-6800}"
  CONFIG_DB_FILE="${prior_db:-$APP_DIR/aria_tasks.json}"
  CONFIG_STALL="${prior_stall:-300}"
  local managed_rpc="http://localhost:${CONFIG_RPC_PORT}/jsonrpc"
  CONFIG_SECRET="$prior_secret"
  if [ "$SECRET_ARG_SET" = 1 ]; then CONFIG_SECRET="$SECRET_ARG"; fi

  if [ "$KEEP_CONFIG" = 1 ]; then
    info "Keeping existing settings (use --reconfigure to change them)."
    CONFIG_RPC="${RPC_URL_ARG:-${prior_rpc:-$DEFAULT_RPC_URL}}"
    if [ -n "$RPC_URL_ARG" ] && [ "$RPC_URL_ARG" != "$prior_rpc" ]; then
      MODE="external"
    elif [ -n "$prior_mode" ]; then
      MODE="$prior_mode"
    else
      case "$CONFIG_RPC" in
        "$managed_rpc"|"http://127.0.0.1:${CONFIG_RPC_PORT}/jsonrpc"|"http://[::1]:${CONFIG_RPC_PORT}/jsonrpc") MODE="auto" ;;
        *) MODE="external" ;;
      esac
    fi
    return
  fi

  CONFIG_RPC="${RPC_URL_ARG:-${prior_rpc:-$DEFAULT_RPC_URL}}"
  detected="$(detect_rpc "$CONFIG_RPC")"

  # ── Non-interactive mode ─────────────────────────────────────
  if [ "$NONINTERACTIVE" = 1 ]; then
    if [ -n "$prior_mode" ] && [ -z "$RPC_URL_ARG" ]; then
      MODE="$prior_mode"
      return
    fi
    if [ -n "$RPC_URL_ARG" ]; then
      MODE="external"
      return
    fi
    case "$detected" in
      open)
        MODE="external"; CONFIG_SECRET=""
        ;;
      secret)
        MODE="external"
        if [ -z "$CONFIG_SECRET" ]; then
          warn "An RPC server at $CONFIG_RPC requires a secret token. Provide it with --rpc-secret."
        fi
        ;;
      none)
        if [ "$CONFIG_RPC" != "$DEFAULT_RPC_URL" ] && [ "$CONFIG_RPC" != "$managed_rpc" ]; then
          # A previously configured (or CLI-supplied) custom endpoint may just
          # be down right now — keep it instead of switching to built-in aria2.
          MODE="external"
        else
          CONFIG_RPC="$managed_rpc"
          MODE="managed"
          CONFIG_SECRET="${CONFIG_SECRET:-$(gen_secret)}"
        fi
        ;;
    esac
    return
  fi

  # ── Interactive: ask the user ────────────────────────────────
  if [ "$detected" = "none" ]; then
    info "No aria2 RPC server detected at $CONFIG_RPC."
    # A previously configured external RPC may simply be down right now —
    # default to keeping it rather than silently switching to built-in aria2.
    if [ "$prior_mode" = "external" ] || [ -n "$RPC_URL_ARG" ] \
       || { [ -n "$prior_rpc" ] && [ "$prior_rpc" != "$DEFAULT_RPC_URL" ] && [ "$prior_rpc" != "$managed_rpc" ]; }; then
      default_ons="y"
    else
      default_ons="n"
    fi
  else
    info "Detected an aria2 RPC server at $CONFIG_RPC ($detected)."
    default_ons="y"
  fi

  if ask_yes "Is an aria2 RPC server already running?" "$default_ons"; then
    MODE="external"
    CONFIG_RPC="$(ask_str "RPC endpoint URL" "$CONFIG_RPC")"
    if [ "$SECRET_ARG_SET" = 0 ]; then
      local entered_secret
      printf 'RPC secret token (hidden; Enter keeps any existing token): ' >&2
      read -rs entered_secret || true
      printf '\n' >&2
      CONFIG_SECRET="${entered_secret:-$prior_secret}"
    fi
  else
    MODE="managed"
    CONFIG_RPC="$managed_rpc"
    CONFIG_SECRET="${CONFIG_SECRET:-$(gen_secret)}"
    info "Using the app's built-in aria2 (it starts and supervises its own daemon)."
  fi

  case "$prior_host" in ''|127.*|localhost|::1) expose_default=n;; *) expose_default=y;; esac
  if ask_yes "Expose the web UI beyond this machine (0.0.0.0)?" "$expose_default"; then
    if [ "$expose_default" = y ]; then CONFIG_HOST="${HOST_ARG:-$prior_host}"
    else CONFIG_HOST="${HOST_ARG:-0.0.0.0}"
    fi
  else
    CONFIG_HOST="${HOST_ARG:-127.0.0.1}"
  fi
}

# ── Write .env ─────────────────────────────────────────────────────

# Managed settings are written afresh. Other values in .env are preserved.
MANAGED_ENV_KEYS="ARIA2_MODE ARIA2_RPC ARIA2_SECRET ARIA2_PORT DB_FILE DOWNLOAD_STALL_SECONDS HOST PORT"

write_env() {
  local prior="$APP_DIR/.env" tmp line key pending=""
  tmp="$(mktemp "${APP_DIR}/.env.tmp.XXXXXX")" \
    || fail "Cannot create a temporary file in ${APP_DIR}."

  {
    printf '# Updated by %s/setup.sh — edit and restart the service to apply.\n' "$APP_NAME"
    printf '# Managed values are refreshed on each run; other variables are preserved.\n\n'
    printf '# aria2 JSON-RPC mode and endpoint\n'
    printf 'ARIA2_MODE=%s\n' "$MODE"
    printf 'ARIA2_RPC=%s\n' "$CONFIG_RPC"
    printf 'ARIA2_SECRET=%s\n' "$CONFIG_SECRET"
    printf 'ARIA2_PORT=%s\n\n' "$CONFIG_RPC_PORT"
    printf '# Task persistence file\n'
    printf 'DB_FILE=%s\n\n' "$CONFIG_DB_FILE"
    printf '# Seconds before aborting a stalled download\n'
    printf 'DOWNLOAD_STALL_SECONDS=%s\n\n' "$CONFIG_STALL"
    printf '# Web UI listen address and port\n'
    printf 'HOST=%s\n' "$CONFIG_HOST"
    printf 'PORT=%s\n' "$CONFIG_PORT"
  } > "$tmp"

  # Append non-managed variables, along with the comment block directly above
  # them. Managed keys are emitted once (above) so duplicates don't survive.
  if [ -f "$prior" ]; then
    while IFS= read -r line || [ -n "$line" ]; do
      case "$line" in
        ''|'#'*) pending="${pending}${line}"$'\n'; continue ;;
      esac
      case "$line" in
        *=*)
          key="${line%%=*}"
          key="${key#"${key%%[![:space:]]*}"}"
          key="${key%"${key##*[![:space:]]}"}"
          case " $MANAGED_ENV_KEYS " in
            *" $key "*) pending=""; continue ;;
          esac
          if [ -n "$pending" ]; then printf '%s' "$pending"; pending=""; fi
          printf '%s\n' "$line"
          ;;
        *) pending="" ;;
      esac
    done < "$prior" >> "$tmp"
  fi

  chmod 600 "$tmp"
  mv -f "$tmp" "$prior"
  ok "Wrote configuration to $prior (custom variables preserved)."
}

# ── Service installation ───────────────────────────────────────────

install_service() {
  if [ "$DISTRO" = "opkg" ]; then
    cat > "$SERVICE_PATH" <<'EOF'
#!/bin/sh /etc/rc.common
START=99
STOP=10
USE_PROCD=1

start_service() {
  procd_open_instance
  procd_set_param command /bin/sh -c 'cd /opt/aria2-webui && exec "$@"' aria2-webui PYTHON_BIN
  procd_append_param command /opt/aria2-webui/aria2-webui.py
  procd_set_param env PYTHONUNBUFFERED=1
  procd_set_param term_timeout 30
  procd_set_param respawn
  procd_set_param stdout 1
  procd_set_param stderr 1
  procd_close_instance
}
EOF
    sed -i "s|PYTHON_BIN|${PYTHON_BIN}|" "$SERVICE_PATH"
    chmod +x "$SERVICE_PATH"
    ok "Wrote OpenWrt init script $SERVICE_PATH."
    return
  fi

  cat > "$SERVICE_PATH" <<EOF
[Unit]
Description=Aria2 Web UI (scheduling download manager)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
ExecStart=${PYTHON_BIN} ${APP_DIR}/aria2-webui.py

# Automatically restart if it crashes
Restart=always
RestartSec=3

Environment=PYTHONUNBUFFERED=1
KillMode=mixed
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF
  ok "Wrote systemd unit $SERVICE_PATH."
}

# ── Start + verify ─────────────────────────────────────────────────

service_action() {
  if [ "$DISTRO" = "opkg" ]; then
    "$SERVICE_PATH" "$1"
  else
    systemctl "$1" "$SERVICE_NAME"
  fi
}

reload_services() {
  [ "$DISTRO" = "opkg" ] || systemctl daemon-reload
}

service_running() {
  [ -f "$SERVICE_PATH" ] || return 1
  if [ "$DISTRO" = "opkg" ]; then
    service_action status >/dev/null 2>&1
  else
    systemctl -q is-active "$SERVICE_NAME"
  fi
}

wait_for_procd_stop() {
  local state i
  for ((i=0; i<32; i++)); do
    state="$(service_action status 2>&1)" || true
    case "$state" in
      inactive) return 0 ;;
      running*|"not running"|"active with no instances") sleep 1 ;;
      *) return 1 ;;
    esac
  done
  return 1
}

start_and_verify() {
  reload_services || return 1
  service_action start || return 1
  info "Waiting for the web UI on port $CONFIG_PORT…"
  local i probe_host="$CONFIG_HOST" url reply
  case "$probe_host" in
    0.0.0.0) probe_host=127.0.0.1 ;;
    ::) probe_host='[::1]' ;;
    *:*) probe_host="[$probe_host]" ;;
  esac
  url="http://${probe_host}:${CONFIG_PORT}/health"
  for i in $(seq 1 30); do
    if service_running && reply="$(curl --noproxy '*' -m 7 -sS "$url" 2>/dev/null)"; then
      if grep -Eq '"aria2_rpc"[[:space:]]*:[[:space:]]*true' <<< "$reply"; then
        ok "Web UI and aria2 RPC are ready."
        service_action enable || return 1
        return
      fi
      if [ "$ACCEPT_RPC_OUTAGE" = 1 ] && grep -Eq '"aria2_rpc"[[:space:]]*:[[:space:]]*false' <<< "$reply"; then
        warn "The updated web UI is running. The existing external aria2 endpoint is still offline."
        RPC_OFFLINE=1
        service_action enable || return 1
        return
      fi
    fi
    sleep 1
  done
  warn "The web UI or aria2 RPC did not become ready. Check the service logs."
  return 1
}

backup_installation() {
  local file
  BACKUP_DIR="$(mktemp -d "$APP_DIR/.upgrade.XXXXXX")"
  for file in "${INSTALL_FILES[@]}"; do
    if [ -f "$APP_DIR/$file" ]; then
      mkdir -p "$(dirname "$BACKUP_DIR/$file")"
      cp -p "$APP_DIR/$file" "$BACKUP_DIR/$file"
    fi
  done
  if [ -f "$SERVICE_PATH" ]; then
    cp -p "$SERVICE_PATH" "$BACKUP_DIR/service"
  fi
}

rollback_installation() {
  local file restored=0
  warn "Setup failed after switching releases. Restoring the previous installation."
  if [ -f "$SERVICE_PATH" ]; then
    service_action stop >/dev/null 2>&1 || {
      if service_running; then
        warn "The updated service could not be stopped."
        return 1
      fi
    }
    if [ "$DISTRO" = "opkg" ] && ! wait_for_procd_stop; then
      warn "Could not confirm that the updated service stopped."
      return 1
    fi
  fi
  for file in "${INSTALL_FILES[@]}"; do
    if [ -f "$BACKUP_DIR/$file" ]; then
      mkdir -p "$(dirname "$APP_DIR/$file")" &&
        cp -p "$BACKUP_DIR/$file" "$APP_DIR/$file" || restored=1
    else
      rm -f "$APP_DIR/$file" || restored=1
    fi
  done
  if [ -f "$BACKUP_DIR/service" ]; then
    cp -p "$BACKUP_DIR/service" "$SERVICE_PATH" || restored=1
  else
    rm -f "$SERVICE_PATH" || restored=1
  fi
  reload_services || restored=1
  if [ "$RESTART_PREVIOUS" = 1 ] && [ "$restored" = 0 ]; then
    if service_action start; then
      ok "Restarted the previous service."
    else
      restored=1
    fi
  fi
  return "$restored"
}

remove_unused_runtime() {
  local python="$1" runtime backup
  case "$python" in
    "$APP_DIR"/venv/bin/python3|"$APP_DIR"/venv.??????/bin/python3) ;;
    *) return 0 ;;
  esac
  runtime="${python%/bin/python3}"
  [ "${runtime%/*}" = "$APP_DIR" ] || return 0
  [ ! -L "$runtime" ] && [ -f "$runtime/pyvenv.cfg" ] || return 0

  for backup in "$APP_DIR"/.upgrade.??????; do
    [ -d "$backup" ] || continue
    if grep -Fxq -- "$python" "$backup/.python-bin" 2>/dev/null \
       || grep -Fq -- "$python" "$backup/service" 2>/dev/null; then
      return 0
    fi
  done

  if rm -rf -- "$runtime"; then
    info "Removed unused Python environment: $runtime"
  else
    warn "Could not remove unused Python environment: $runtime"
  fi
}

finish_setup() {
  local result="$1" keep_runtime=0 previous_python=""
  trap - EXIT INT TERM
  if [ "$result" != 0 ] && [ "$ROLLBACK_ARMED" = 1 ] && [ "$UPGRADE_COMMITTED" = 0 ]; then
    if ! rollback_installation; then
      keep_runtime=1
      warn "Automatic rollback was incomplete. Recovery files are in $BACKUP_DIR."
    fi
  fi
  if [ -n "$NEW_RUNTIME" ] && [ "$keep_runtime" = 0 ] \
      && { [ "$UPGRADE_COMMITTED" = 0 ] || [ "$PYTHON_BIN" != "$NEW_RUNTIME/bin/python3" ]; }; then
    rm -rf "$NEW_RUNTIME"
  fi
  if [ -n "$BACKUP_DIR" ]; then
    if [ "$keep_runtime" = 0 ] && [ "$result" = 0 ]; then
      if [ -f "$BACKUP_DIR/.python-bin" ]; then
        previous_python="$(cat "$BACKUP_DIR/.python-bin")"
      elif grep -Fq -- "$APP_DIR/venv/bin/python3" "$BACKUP_DIR/service" 2>/dev/null; then
        previous_python="$APP_DIR/venv/bin/python3"
      fi
      if rm -rf "$BACKUP_DIR"; then
        if [ "$UPGRADE_COMMITTED" = 1 ] && [ "$previous_python" != "$PYTHON_BIN" ]; then
          remove_unused_runtime "$previous_python"
        fi
      else
        warn "Could not remove private setup backup: $BACKUP_DIR"
      fi
    else
      info "Private setup backup: $BACKUP_DIR"
    fi
  fi
  exit "$result"
}

# ── Summary ────────────────────────────────────────────────────────

web_url() {
  local ip
  if [ "$CONFIG_HOST" = "0.0.0.0" ]; then
    ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    [ -n "$ip" ] || ip="<this-machine-ip>"
    printf 'http://%s:%s' "$ip" "$CONFIG_PORT"
  elif [[ "$CONFIG_HOST" == *:* ]]; then
    printf 'http://[%s]:%s' "$CONFIG_HOST" "$CONFIG_PORT"
  else
    printf 'http://%s:%s' "$CONFIG_HOST" "$CONFIG_PORT"
  fi
}

download_mode() {
  if [ "$MODE" = "external" ]; then
    if [ -n "$CONFIG_SECRET" ]; then
      printf 'using existing RPC at %s (secret set)' "$CONFIG_RPC"
    else
      printf 'using existing RPC at %s (no secret)' "$CONFIG_RPC"
    fi
  elif [ "$MODE" = "managed" ]; then
    printf 'managed by the app (built-in aria2c, %s)' \
      "$([ -n "$CONFIG_SECRET" ] && echo "secret set" || echo "no secret")"
  else
    printf 'auto-detecting aria2 at %s' "$CONFIG_RPC"
  fi
}

summary() {
  local status_cmd log_cmd
  if [ "$DISTRO" = "opkg" ]; then
    status_cmd="/etc/init.d/${SERVICE_NAME} status"
    log_cmd="logread | grep aria2-webui"
  else
    status_cmd="systemctl status ${SERVICE_NAME}"
    log_cmd="journalctl -u ${SERVICE_NAME} -f"
  fi

  printf '\n'
  if [ "$RPC_OFFLINE" = 1 ]; then
    warn "aria2-webui is installed; downloads will resume when the external aria2 reconnects."
  elif [ "$1" = 0 ]; then
    ok "aria2-webui is installed and ready."
  else
    warn "aria2-webui is installed but not ready."
  fi
  printf '\n'
  info "Web UI:    $(web_url)"
  info "Downloads: $(download_mode)"
  printf '\n'
  printf '  Check status:  %s\n' "$status_cmd"
  printf '  Live logs:     %s\n' "$log_cmd"
  if [ "$DISTRO" = "opkg" ]; then
    printf '  Restart:       /etc/init.d/%s restart\n' "$SERVICE_NAME"
  else
    printf '  Restart:       systemctl restart %s\n' "$SERVICE_NAME"
  fi
  printf '  Uninstall:     sudo bash %s --uninstall\n' "$0"
  printf '\n'
  if [ "$CONFIG_HOST" != "0.0.0.0" ]; then
    info 'To access it from other devices, re-run with "y" at the expose question or --host 0.0.0.0.'
  fi
}

# ── Uninstall ──────────────────────────────────────────────────────

do_uninstall() {
  local DISTRO=systemd SERVICE_PATH state file
  info "Stopping and removing services…"
  SERVICE_PATH="$(service_path)"
  if [ -e "$SERVICE_PATH" ]; then
    service_action stop || warn "systemd reported an error while stopping $SERVICE_NAME."
    state="$(systemctl show --property=ActiveState --value "$SERVICE_NAME")" \
      || fail "Could not verify that $SERVICE_NAME stopped; installation kept."
    case "$state" in
      inactive|failed) ;;
      *) fail "$SERVICE_NAME is still $state; installation kept." ;;
    esac
    service_action disable || fail "Could not disable $SERVICE_NAME; installation kept."
    rm -f "$SERVICE_PATH"
    reload_services
  fi

  DISTRO=opkg
  SERVICE_PATH="$(service_path)"
  if [ -e "$SERVICE_PATH" ]; then
    service_action stop || warn "procd reported an error while stopping $SERVICE_NAME."
    wait_for_procd_stop || fail "Could not confirm that $SERVICE_NAME stopped; installation kept."
    service_action disable || fail "Could not disable $SERVICE_NAME; installation kept."
    rm -f "$SERVICE_PATH"
  fi
  if [ -f "$APP_DIR/.python-bin" ]; then
    remove_unused_runtime "$(cat "$APP_DIR/.python-bin")"
  fi
  for file in "${APP_FILES[@]}" .python-bin; do
    rm -f "$APP_DIR/$file"
  done
  rmdir "$APP_DIR/templates" "$APP_DIR/static" 2>/dev/null || true
  remove_unused_runtime "$APP_DIR/venv/bin/python3"
  ok "Uninstalled ${APP_NAME}. Configuration, downloads, task data and installed packages were kept."
}

# ── Main ───────────────────────────────────────────────────────────

service_path() {
  if [ "$DISTRO" = "opkg" ]; then
    printf '/etc/init.d/%s\n' "$SERVICE_NAME"
  else
    printf '/etc/systemd/system/%s.service\n' "$SERVICE_NAME"
  fi
}

lock_setup() {
  if [ -d "$APP_DIR" ] && command -v flock >/dev/null 2>&1; then
    exec 9>"$APP_DIR/.setup.lock"
    flock -n 9 || fail "Another setup is already running."
  fi
}

main() {
  parse_args "$@"
  require_root
  if [ "$UNINSTALL" = 1 ]; then
    lock_setup
    do_uninstall
    return
  fi
  detect_distro
  SERVICE_PATH="$(service_path)"
  local file
  for file in "${REQUIRED_FILES[@]}"; do
    [ -f "$SCRIPT_DIR/$file" ] || fail "Missing $file in $SCRIPT_DIR — run setup from the project directory."
  done
  mkdir -p "$APP_DIR"
  lock_setup
  trap 'finish_setup "$?"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM

  if ! command -v python3 >/dev/null 2>&1 || ! command -v curl >/dev/null 2>&1; then
    install_packages
  fi
  decide_config
  case "$MODE" in
    managed|auto)
      if ! command -v aria2c >/dev/null 2>&1 && [ "$(detect_rpc "$CONFIG_RPC")" = "none" ]; then
        install_packages
      fi
      ;;
    external) ;;
    *) fail "ARIA2_MODE must be auto, managed or external. Check $APP_DIR/.env." ;;
  esac
  install_deps
  ACCEPT_RPC_OUTAGE=0 RPC_OFFLINE=0
  if service_running; then
    RESTART_PREVIOUS=1
    if [ "$KEEP_CONFIG" = 1 ] && [ "$MODE" = "external" ] && [ -z "$RPC_URL_ARG" ] \
       && [ "$SECRET_ARG_SET" = 0 ] && [ "$(detect_rpc "$CONFIG_RPC")" = "none" ]; then
      ACCEPT_RPC_OUTAGE=1
    fi
  fi

  backup_installation
  ROLLBACK_ARMED=1
  if [ "$RESTART_PREVIOUS" = 1 ] || { [ "$DISTRO" != "opkg" ] && [ -f "$SERVICE_PATH" ]; }; then
    service_action stop || fail "Could not stop the existing ${SERVICE_NAME} service."
    if [ "$DISTRO" = "opkg" ] && ! wait_for_procd_stop; then
      fail "Could not confirm that the existing ${SERVICE_NAME} service stopped."
    fi
  fi
  install_app_files
  write_env
  install_service
  start_and_verify || return 1
  UPGRADE_COMMITTED=1
  summary 0
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
