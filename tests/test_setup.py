import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "setup.sh"


class SetupUpgradeTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Path(directory.name) / "install"
        self.app.mkdir()
        self.env = self.app / ".env"

    def run_setup_functions(self, commands):
        preamble = """
source "$1"
APP_DIR="$2"
SERVICE_PATH="$APP_DIR/test.service"
DISTRO=apt
"""
        return subprocess.run(
            ["bash", "-c", preamble + "\n" + commands, "setup-test", str(SCRIPT), str(self.app)],
            capture_output=True, text=True, check=False,
        )

    def test_keeps_legacy_settings_and_applies_only_explicit_override(self):
        self.env.write_text(
            ' HOST = "0.0.0.0"\nPORT=5123\nARIA2_RPC=https://my-rpc.test/jsonrpc\n'
            'ARIA2_SECRET=old-secret\nDB_FILE=/srv/media/aria_tasks.json\n'
        )
        result = self.run_setup_functions("""
detect_rpc() { fail "Upgrade should not guess the existing RPC mode with a probe."; }
ask_yes() { fail "Upgrade should not prompt."; }
parse_args --port 6000 --rpc-secret ''
decide_config
printf '%s\\n' "$CONFIG_HOST" "$CONFIG_PORT" "$MODE" "$CONFIG_RPC" "$CONFIG_SECRET" "$CONFIG_DB_FILE"
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines()[-6:],
                         ["0.0.0.0", "6000", "external", "https://my-rpc.test/jsonrpc", "", "/srv/media/aria_tasks.json"])

    def test_rollback_restores_config_code_and_previous_service(self):
        self.env.write_text("HOST=localhost\n")
        script = self.app / "aria2-webui.py"
        script.write_text("# installed version\n")
        unit = self.app / "test.service"
        unit.write_text("installed unit")
        asset = self.app / "static" / "app.js"
        asset.parent.mkdir()
        asset.write_text("// installed version\n")
        previous = self.app / "venv.abcdef"
        previous.mkdir()
        (previous / "pyvenv.cfg").touch()
        marker = self.app / ".python-bin"
        marker.write_text(f"{previous}/bin/python3\n")
        result = self.run_setup_functions("""
reload_services() { printf 'reload\\n' >> "$APP_DIR/actions"; }
service_action() { printf '%s\\n' "$1" >> "$APP_DIR/actions"; }
backup_installation
NEW_RUNTIME="$APP_DIR/venv.123456"
mkdir "$NEW_RUNTIME"
ROLLBACK_ARMED=1 RESTART_PREVIOUS=1
trap 'finish_setup "$?"' EXIT
printf 'replacement' > "$APP_DIR/aria2-webui.py"
printf 'replacement' > "$APP_DIR/static/app.js"
printf 'replacement' > "$APP_DIR/.env"
printf 'replacement' > "$APP_DIR/.python-bin"
printf 'replacement' > "$SERVICE_PATH"
exit 1
""")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(script.read_text(), "# installed version\n")
        self.assertEqual(asset.read_text(), "// installed version\n")
        self.assertEqual(self.env.read_text(), "HOST=localhost\n")
        self.assertEqual(unit.read_text(), "installed unit")
        self.assertEqual(marker.read_text(), f"{previous}/bin/python3\n")
        self.assertTrue(previous.is_dir())
        self.assertFalse((self.app / "venv.123456").exists())
        self.assertEqual(self.app.joinpath("actions").read_text(), "stop\nreload\nstart\n")

    def test_successful_upgrade_removes_only_an_unreferenced_previous_runtime(self):
        for retain_backup in (False, True):
            with self.subTest(retain_backup=retain_backup):
                previous = self.app / ("venv.backup" if retain_backup else "venv.old001")
                previous.mkdir()
                (previous / "pyvenv.cfg").touch()
                (self.app / ".python-bin").write_text(f"{previous}/bin/python3\n")
                if retain_backup:
                    backup = self.app / ".upgrade.manual"
                    backup.mkdir()
                    (backup / "service").write_text(f"ExecStart={previous}/bin/python3 aria2-webui.py\n")
                result = self.run_setup_functions("""
backup_installation
NEW_RUNTIME="$APP_DIR/venv.new001"
mkdir -p "$NEW_RUNTIME"
touch "$NEW_RUNTIME/pyvenv.cfg"
PYTHON_BIN="$NEW_RUNTIME/bin/python3"
printf '%s\\n' "$PYTHON_BIN" > "$APP_DIR/.python-bin"
UPGRADE_COMMITTED=1
finish_setup 0
""")
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(previous.is_dir(), retain_backup)
                self.assertTrue((self.app / "venv.new001").is_dir())

    def test_normal_upgrade_prepares_first_and_keeps_state_in_place(self):
        database = self.app / "data" / "aria_tasks.json"
        database.parent.mkdir()
        self.env.write_text(
            f"HOST=127.0.0.1\nPORT=5182\nARIA2_MODE=external\nEXTRA_SETTING=keep\nDB_FILE={database}\n"
        )
        database.write_text('{"tasks":[]}')
        session = database.with_suffix(".json.aria2-session")
        session.write_text("saved session")
        (self.app / "test.service").write_text("installed unit")
        result = self.run_setup_functions("""
require_root() { :; }
detect_distro() { DISTRO=apt; }
service_path() { printf '%s/test.service\\n' "$APP_DIR"; }
detect_rpc() { printf 'open\\n'; }
install_packages() { :; }
install_deps() {
    PYTHON_BIN="$(command -v python3)"
    printf 'prepare\\n' >> "$APP_DIR/actions"
}
service_running() { return 0; }
service_action() {
    [ "$1" = stop ]
    printf 'stop\\n' >> "$APP_DIR/actions"
    printf '{"tasks":[],"latest":true}' > "$APP_DIR/data/aria_tasks.json"
}
install_service() { printf 'replacement' > "$SERVICE_PATH"; }
start_and_verify() {
    [ "$CONFIG_DB_FILE" = "$APP_DIR/data/aria_tasks.json" ]
    printf 'start\\n' >> "$APP_DIR/actions"
}
main
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.app / "actions").read_text(), "prepare\nstop\nstart\n")
        self.assertTrue(json.loads(database.read_text())["latest"])
        self.assertEqual(session.read_text(), "saved session")
        self.assertIn("PORT=5182", self.env.read_text())
        self.assertIn("EXTRA_SETTING=keep", self.env.read_text())
        for relative in ("templates/index.html", "static/app.css", "static/app.js"):
            self.assertEqual((self.app / relative).read_bytes(), (SCRIPT.parent / relative).read_bytes())

    def test_uninstall_leaves_files_when_systemd_service_is_still_running(self):
        unit = self.app / "test.service"
        unit.touch()
        script = self.app / "aria2-webui.py"
        script.touch()
        result = self.run_setup_functions("""
service_path() { printf '%s/test.service\\n' "$APP_DIR"; }
systemctl() {
    case "$1" in
        stop) return 1 ;;
        show) printf 'deactivating\\n' ;;
        *) fail "Unexpected service operation: $1" ;;
    esac
}
do_uninstall
""")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("still deactivating", result.stderr)
        self.assertTrue(unit.is_file())
        self.assertTrue(script.is_file())

    def test_openwrt_init_and_uninstall_with_procd_status(self):
        self.env.write_text("HOST=127.0.0.1\n")
        db = self.app / "aria_tasks.json"
        db.write_text('{"tasks":[]}')
        session = self.app / "aria_tasks.json.aria2-session"
        session.write_text("session data")
        result = self.run_setup_functions("""
DISTRO=opkg
service_path() { printf '%s/%s.service\\n' "$APP_DIR" "$DISTRO"; }
SERVICE_PATH="$(service_path)"
PYTHON_BIN=/usr/bin/python3
install_app_files
install_service
sh -n "$SERVICE_PATH"
grep -q 'procd_set_param command .* /usr/bin/python3' "$SERVICE_PATH"
service_action() {
    [ "$DISTRO" = opkg ] || fail "Unexpected service manager."
    case "$1" in
        stop|disable) printf '%s\\n' "$1" >> "$APP_DIR/actions" ;;
        status)
            if [ ! -f "$APP_DIR/stopped" ]; then
                touch "$APP_DIR/stopped"
                printf 'running\\n'
            else
                printf 'inactive\\n'
                return 3
            fi ;;
    esac
}
sleep() { :; }
do_uninstall
""")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.app / "opkg.service").exists())
        self.assertFalse((self.app / "static" / "app.js").exists())
        self.assertFalse((self.app / "templates" / "index.html").exists())
        self.assertEqual((self.app / "actions").read_text(), "stop\ndisable\n")
        self.assertEqual(self.env.read_text(), "HOST=127.0.0.1\n")
        self.assertEqual(db.read_text(), '{"tasks":[]}')
        self.assertEqual(session.read_text(), "session data")
