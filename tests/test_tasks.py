import importlib.util
import json
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


class TaskTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        script = Path(__file__).resolve().parents[1] / "aria2-webui.py"
        spec = importlib.util.spec_from_file_location("tasks_test_app", script)
        self.app = importlib.util.module_from_spec(spec)
        with patch.dict("os.environ"):
            spec.loader.exec_module(self.app)
        self.app._DB_FILE = str(self.root / "tasks.json")
        self.app.scheduler.init_app(self.app.app)
        self.app.scheduler.start(paused=True)
        self.addCleanup(self.app.scheduler.shutdown)
        self.client = self.app.app.test_client()
        self.payload = {
            "urls": "https://example.test/first\nhttps://example.test/second",
            "dest_folder": str(self.root / "downloads"),
            "start_time": "23:00",
        }

    def create_task(self, **changes):
        response = self.client.post("/schedule", json={**self.payload, **changes})
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.json["id"]

    def reload_tasks(self):
        self.app.scheduler.remove_all_jobs()
        self.app.job_status.clear()
        self.app.job_cron_params.clear()
        self.app._completed_jobs.clear()
        self.app._load_tasks()

    def active_task(self, status="running"):
        url = self.payload["urls"].splitlines()[0]
        jid = self.create_task(start_now=True, urls=url)
        self.app.job_status[jid].update(
            status=status, active={"gid": "saved-gid", "url": url}, dl_paused=status == "paused"
        )
        self.assertTrue(self.app._save_tasks())
        return jid

    def test_corrupt_task_file_stops_startup_without_touching_the_file(self):
        db = Path(self.app._DB_FILE)
        db.write_bytes(b'{"tasks": [')
        self.app._ARIA2_MODE = "external"
        with patch.object(self.app.scheduler, "init_app"), patch.object(self.app.scheduler, "start"), \
                patch.object(self.app.scheduler, "shutdown"), patch("signal.signal"), \
                patch("logging.basicConfig"), patch("sys.argv", ["aria2-webui.py", "--port", "5000"]), \
                patch.object(self.app, "_aria2_version", side_effect=AssertionError("Unexpected RPC probe")):
            with self.assertRaisesRegex(SystemExit, r"Cannot load task file .*tasks\.json"):
                self.app.main()
        self.assertEqual(db.read_bytes(), b'{"tasks": [')

    def test_unreadable_task_file_is_not_treated_as_missing(self):
        with patch("builtins.open", side_effect=PermissionError("Permission denied")):
            with self.assertRaisesRegex(self.app.TaskFileError, "Permission denied"):
                self.app._load_tasks()

    def test_invalid_record_is_not_silently_skipped(self):
        db = Path(self.app._DB_FILE)
        data = json.dumps({"tasks": [{"id": "saved", "folder": str(self.root),
                                      "urls": self.payload["urls"].splitlines(), "hour": 25, "minute": 0}]})
        db.write_text(data)
        with self.assertRaisesRegex(self.app.TaskFileError, "invalid task #1"):
            self.app._load_tasks()
        self.assertEqual(db.read_text(), data)

    def test_legacy_task_list_still_loads(self):
        Path(self.app._DB_FILE).write_text(json.dumps([{
            "id": "legacy", "folder": str(self.root), "urls": self.payload["urls"].splitlines(),
            "hour": 23, "minute": 0,
        }]))
        self.app._load_tasks()
        self.assertEqual(self.client.get("/jobs").json[0]["id"], "legacy")

    def test_edit_validates_before_changing_existing_task(self):
        jid = self.create_task()
        before = self.client.get("/jobs").json
        for changes in ({"start_time": "25:00"}, {"urls": "https://"}, {"dest_folder": ""}):
            with self.subTest(changes=changes):
                result = self.client.post(f"/edit/{jid}", json={**self.payload, **changes})
                self.assertEqual(result.status_code, 400)
                self.assertEqual(self.client.get("/jobs").json, before)
        self.reload_tasks()
        self.assertEqual(self.client.get("/jobs").json[0]["time"], "23:00")

    def test_edit_that_cannot_be_saved_rolls_back(self):
        jid = self.create_task()
        with patch.object(self.app, "_save_tasks", return_value=False):
            result = self.client.post(f"/edit/{jid}", json={**self.payload, "start_time": "07:30"})
        self.assertEqual(result.status_code, 503)
        self.assertEqual(self.client.get("/jobs").json[0]["time"], "23:00")

    def test_active_control_does_not_call_aria2_if_intent_cannot_be_saved(self):
        jid = self.active_task()
        for action in ("delete", "dl_pause", "dl_resume"):
            with self.subTest(action=action), patch.object(self.app, "_save_tasks", return_value=False), \
                    patch.object(self.app, "_rpc") as rpc:
                response = self.client.post(f"/control/{action}/{jid}")
                self.assertEqual(response.status_code, 503)
                rpc.assert_not_called()
                self.assertFalse(self.app.job_status[jid].get("pending_action"))

    def test_jobs_reports_storage_error_until_a_save_succeeds(self):
        with self.assertLogs(self.app.log, level="ERROR"), \
                patch.object(self.app.os, "replace", side_effect=PermissionError("Read only")):
            response = self.client.post("/schedule", json=self.payload)
        self.assertEqual(response.status_code, 503)
        jobs = self.client.get("/jobs")
        self.assertEqual(jobs.json, [])
        self.assertEqual(jobs.headers["X-Task-Save-Failed"], "true")
        self.app._dispatch_queue()
        self.assertEqual(self.client.get("/jobs").headers["X-Task-Save-Failed"], "false")

    def test_saved_delete_replays_after_lost_rpc_response_and_failed_commit(self):
        jid = self.active_task()
        save = self.app._save_tasks

        def fail_delete_commit(**kwargs):
            return False if kwargs.get("omit_job") else save(**kwargs)

        with patch.object(self.app, "_save_tasks", side_effect=fail_delete_commit), \
                patch.object(self.app, "_rpc", side_effect=[
                    {"status": "active"}, self.app.RPCUnavailable(), {"status": "removed"}
                ]) as rpc:
            response = self.client.post(f"/control/delete/{jid}")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(rpc.call_args_list[1].args, ("aria2.forceRemove", ["saved-gid"]))
        self.reload_tasks()
        self.assertEqual(self.app.job_status[jid]["pending_action"], "delete")
        with patch.object(self.app, "_rpc", side_effect=self.app.RPCRejected("GID saved-gid is not found")) as rpc:
            self.app._dispatch_queue()
            rpc.assert_called_once_with("aria2.tellStatus", ["saved-gid"], strict=True)
        self.reload_tasks()
        self.assertEqual(self.client.get("/jobs").json, [])

    def test_idle_supervisor_and_jobs_route_do_not_probe_aria2(self):
        with patch.object(self.app, "_rpc") as rpc, \
                patch.object(self.app._shutdown_flag, "wait", side_effect=[False, False, True]):
            self.app._download_supervisor()
            self.assertEqual(self.client.get("/jobs").json, [])
            rpc.assert_not_called()

    def test_health_probes_aria2_only_on_request(self):
        with patch.object(self.app, "_rpc", side_effect=[None, {"version": "test"}]) as rpc:
            self.assertEqual(self.client.get("/health").status_code, 503)
            ready = self.client.get("/health")
            self.assertEqual(ready.status_code, 200)
            self.assertTrue(ready.json["aria2_rpc"])
            self.assertEqual([call.args for call in rpc.call_args_list],
                             [("aria2.getVersion",), ("aria2.getVersion",)])

    def test_refused_submission_keeps_download_queued_without_a_gid(self):
        jid = self.create_task(start_now=True)
        job = self.app.scheduler.get_job(jid)
        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            self.app._ARIA2_RPC = f"http://127.0.0.1:{unused.getsockname()[1]}/jsonrpc"
            with patch.object(self.app._RPC_SESSION, "trust_env", False):
                self.app._run_job(jid, *job.args[:2])
        self.assertEqual(self.app.job_status[jid]["status"], "queued")
        self.assertGreater(self.app.job_status[jid]["retry_after"], 0)
        self.assertFalse(self.app.job_status[jid]["active"])
        self.reload_tasks()
        self.assertEqual(self.app.job_status[jid]["status"], "queued")
        self.assertFalse(self.app.job_status[jid]["active"])

    def test_pause_and_resume_reconcile_lost_rpc_responses(self):
        jid = self.active_task()
        for action, before, after, method in (
            ("dl_pause", "active", "paused", "aria2.forcePause"),
            ("dl_resume", "paused", "waiting", "aria2.unpause"),
        ):
            with self.subTest(action=action), patch.object(self.app, "_rpc", side_effect=[
                {"status": before}, self.app.RPCUnavailable(), {"status": after}
            ]) as rpc:
                response = self.client.post(f"/control/{action}/{jid}")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(rpc.call_args_list[1].args, (method, ["saved-gid"]))
                self.assertEqual(self.app.job_status[jid]["dl_paused"], after == "paused")
                saved = json.loads(Path(self.app._DB_FILE).read_text())["tasks"][0]
                self.assertEqual(saved["dl_paused"], after == "paused")
                self.assertIsNone(saved["pending_action"])

    def test_resume_is_replayed_after_restart_if_aria2_is_unavailable(self):
        jid = self.active_task(status="paused")
        with patch.object(self.app, "_rpc", side_effect=self.app.RPCUnavailable):
            self.assertEqual(self.client.post(f"/control/dl_resume/{jid}").status_code, 202)
        self.reload_tasks()
        st = self.app.job_status[jid]
        self.assertEqual(st["pending_action"], "dl_resume")
        self.app._owns_aria2 = True
        with patch.object(self.app, "_rpc", side_effect=[
            {"status": "paused"}, "saved-gid", {"status": "waiting"}, "OK"
        ]) as rpc:
            self.assertTrue(self.app._settle_download_action(jid, st))
            self.assertEqual(rpc.call_args.args, ("aria2.saveSession",))
        self.reload_tasks()
        self.assertFalse(self.app.job_status[jid]["dl_paused"])
        self.assertIsNone(self.app.job_status[jid]["pending_action"])

    def test_completion_history_and_task_removal_commit_together(self):
        jid = self.active_task()
        job = self.app.scheduler.get_job(jid)
        save = self.app._save_tasks
        with patch.object(self.app, "_save_tasks",
                          side_effect=lambda **kw: False if kw.get("omit_job") else save(**kw)), \
                patch.object(self.app, "_rpc", return_value={"status": "complete"}):
            self.app._run_job(jid, *job.args[:2])
        self.assertEqual(self.client.get("/completed").json, [])
        self.assertEqual(self.app.job_status[jid]["status"], "finishing")
        self.reload_tasks()
        with patch.object(self.app, "_rpc") as rpc:
            self.app._dispatch_queue()
            rpc.assert_not_called()
        self.reload_tasks()
        self.assertEqual(self.client.get("/jobs").json, [])
        self.assertEqual(len(self.client.get("/completed").json), 1)

    def test_destination_failure_does_not_leave_a_running_task(self):
        self.root.joinpath("downloads").touch()
        jid = self.create_task(start_now=True)
        job = self.app.scheduler.get_job(jid)
        self.app._run_job(jid, *job.args[:2])
        task = self.client.get("/jobs").json[0]
        self.assertEqual(task["status"], "failed")
        self.assertEqual(task["failed_urls"], self.payload["urls"].splitlines())
        self.reload_tasks()
        self.assertEqual(self.client.get("/jobs").json[0]["status"], "failed")

    def test_saved_gid_is_reconciled_without_resubmitting(self):
        url = self.payload["urls"].splitlines()[0]
        jid = self.create_task(start_now=True, urls=url)
        self.app.job_status[jid].update(status="running", active={"gid": "saved-gid", "url": url})
        self.assertTrue(self.app._save_tasks())
        self.reload_tasks()
        self.assertEqual(self.app.job_status[jid]["status"], "queued")

        with patch.object(self.app, "_rpc", return_value={"status": "complete"}) as rpc:
            job = self.app.scheduler.get_job(jid)
            self.app._run_job(jid, *job.args[:2])
        rpc.assert_called_once_with("aria2.tellStatus", ["saved-gid"], strict=True)
        self.assertEqual(self.client.get("/jobs").json, [])
        self.assertEqual(self.client.get("/completed").json[0]["files"], 1)

    def test_rpc_timeout_retains_gid_for_recovery(self):
        url = self.payload["urls"].splitlines()[0]
        jid = self.create_task(start_now=True, urls=url)
        self.app.job_status[jid]["active"] = {"gid": "saved-gid", "url": url}
        self.app._RPC_RECOVERY_SECONDS = 0
        with patch.object(self.app, "_rpc", side_effect=self.app.RPCUnavailable):
            self.app._run_job(jid, *self.app.scheduler.get_job(jid).args[:2])
        task = self.client.get("/jobs").json[0]
        self.assertEqual(task["status"], "failed")
        self.assertTrue(task["has_active_download"])
        saved = json.loads(Path(self.app._DB_FILE).read_text())["tasks"][0]
        self.assertEqual(saved["active"]["gid"], "saved-gid")

    def test_missing_gid_fails_the_link_without_resubmitting(self):
        url = self.payload["urls"].splitlines()[0]
        jid = self.create_task(start_now=True, urls=url)
        self.app.job_status[jid]["active"] = {"gid": "saved-gid", "url": url}
        with patch.object(self.app, "_rpc", side_effect=self.app.RPCRejected("GID saved-gid is not found")) as rpc:
            self.app._run_job(jid, *self.app.scheduler.get_job(jid).args[:2])
        rpc.assert_called_once_with("aria2.tellStatus", ["saved-gid"], strict=True)
        task = self.client.get("/jobs").json[0]
        self.assertEqual(task["failed_urls"], [url])
        self.assertFalse(task["has_active_download"])

    def test_start_now_does_not_erase_a_daily_schedule(self):
        jid = self.create_task()
        before = self.client.get("/jobs").json[0]["next_run_at"]
        self.assertEqual(self.client.post(f"/control/start_now/{jid}").status_code, 200)
        self.reload_tasks()
        entry = self.client.get("/jobs").json[0]
        self.assertEqual(entry["status"], "queued")
        self.assertEqual(entry["next_run_at"], before)

    def test_per_link_retry_keeps_other_failures_after_reload(self):
        jid = self.create_task(start_now=True)
        first, second = self.payload["urls"].splitlines()
        self.app.job_status[jid].update(status="failed", failed=[first, second])
        response = self.client.post(f"/control/retry_url/{jid}", json={"url": second})
        self.assertEqual(response.status_code, 200)
        self.reload_tasks()
        with patch.object(self.app, "_download_link", return_value=("done", "")) as download:
            self.app._run_job(jid, *self.app.scheduler.get_job(jid).args[:2])
        download.assert_called_once_with(jid, second, self.payload["dest_folder"])
        task = self.client.get("/jobs").json[0]
        self.assertEqual(task["failed_urls"], [first])
        self.assertEqual(task["done_count"], 1)

    def test_retry_does_not_complete_a_task_with_unattempted_links(self):
        jid = self.create_task()
        first, _ = self.payload["urls"].splitlines()
        self.app.job_status[jid].update(status="failed", failed=[first])
        response = self.client.post(f"/control/retry_failed/{jid}")
        self.assertEqual(response.status_code, 200)
        with patch.object(self.app, "_download_link", return_value=("done", "")):
            self.app._run_job(jid, *self.app.scheduler.get_job(jid).args[:2])
        task = self.client.get("/jobs").json[0]
        self.assertEqual(task["status"], "waiting")
        self.assertEqual(task["done_count"], 1)
        self.assertEqual(self.client.get("/completed").json, [])

    def test_lan_requests_need_no_login_or_download_folder_configuration(self):
        base_url = "http://192.168.0.10:5000"
        with patch("sys.argv", ["aria2-webui.py", "--host", "0.0.0.0", "--port", "5000"]):
            self.assertEqual(self.app._parse_args().host, "0.0.0.0")
        destination = self.root / "custom-destination"
        response = self.client.post("/create_path", base_url=base_url, json={"path": str(destination)})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(destination.is_dir())
        response = self.client.post("/schedule", base_url=base_url,
                                    json={**self.payload, "dest_folder": str(destination)})
        self.assertEqual(response.status_code, 200)
        jobs = self.client.get("/jobs", base_url=base_url).json
        self.assertEqual(jobs[0]["folder"], str(destination))

    def test_downloads_use_original_overwrite_behavior(self):
        with patch.object(self.app, "_rpc") as rpc:
            self.app._add_uri("https://example.test/first", str(self.root), "download-id")
        _, options = rpc.call_args.args[1]
        self.assertEqual(options["allow-overwrite"], "true")
        self.assertEqual(options["auto-file-renaming"], "false")


if __name__ == "__main__":
    unittest.main()
