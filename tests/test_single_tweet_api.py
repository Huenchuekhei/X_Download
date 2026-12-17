"""Integration and API tests for single-tweet Shortcut endpoints and GUI queue projection."""

from __future__ import annotations

import gc
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import x_downloader as xdl
import xdl_gui
from xdl.db import QueueStore, TaskStatus
from xdl.redact import GLOBAL_REDACTOR


class SingleTweetApiTests(unittest.TestCase):
    """Verify /api/shortcut/single auth, async enqueue, dedup, status, snapshot, and retries."""

    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.xdl_home = self.base / "xdl_home"
        self.xdl_home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.xdl_home / "queue.sqlite3"
        self.downloads_dir = self.base / "downloads"
        self.downloads_dir.mkdir(parents=True, exist_ok=True)

        self._saved_paths = {
            "XDL_HOME": xdl.XDL_HOME,
            "QUEUE_FILE": xdl.QUEUE_FILE,
            "ARCHIVE_FILE": xdl.ARCHIVE_FILE,
            "LEDGER_FILE": xdl.LEDGER_FILE,
            "STATE_FILE": xdl_gui.STATE_FILE,
            "AUTH_FILE": xdl_gui.AUTH_FILE,
            "AUTH_DB_FILE": xdl_gui.AUTH_DB_FILE,
            "RCLONE_CONFIG_FILE": xdl_gui.RCLONE_CONFIG_FILE,
        }
        xdl.XDL_HOME = self.xdl_home
        xdl.QUEUE_FILE = self.xdl_home / "retry_queue.json"
        xdl.ARCHIVE_FILE = self.xdl_home / "archive.sqlite3"
        xdl.LEDGER_FILE = self.xdl_home / "downloads.sqlite3"
        xdl_gui.STATE_FILE = self.xdl_home / "gui_state.json"
        xdl_gui.AUTH_FILE = self.xdl_home / "auth.json"
        xdl_gui.AUTH_DB_FILE = self.xdl_home / "auth.sqlite3"
        xdl_gui.RCLONE_CONFIG_FILE = self.xdl_home / "rclone.conf"

        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "XDL_HOME": str(self.xdl_home),
                "XDL_QUEUE_DB_PATH": str(self.db_path),
                "XDL_OUTPUT_DIR": str(self.downloads_dir),
                "XDL_ALTARE_ENABLED": "false",
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        xdl.XDL_HOME = self._saved_paths["XDL_HOME"]
        xdl.QUEUE_FILE = self._saved_paths["QUEUE_FILE"]
        xdl.ARCHIVE_FILE = self._saved_paths["ARCHIVE_FILE"]
        xdl.LEDGER_FILE = self._saved_paths["LEDGER_FILE"]
        xdl_gui.STATE_FILE = self._saved_paths["STATE_FILE"]
        xdl_gui.AUTH_FILE = self._saved_paths["AUTH_FILE"]
        xdl_gui.AUTH_DB_FILE = self._saved_paths["AUTH_DB_FILE"]
        xdl_gui.RCLONE_CONFIG_FILE = self._saved_paths["RCLONE_CONFIG_FILE"]
        gc.collect()
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def _start_server(self, *, require_auth: bool = False) -> tuple[xdl_gui.AppState, Any, str]:
        app = xdl_gui.AppState(
            state_file=xdl_gui.STATE_FILE,
            cloud_mode=False,
            require_auth=require_auth,
            start_background=False,
        )
        if require_auth:
            app.auth.set_credentials("admin", "TestPass123!")
        server = xdl_gui.serve(app, host="127.0.0.1", port=0)
        port = server.server_address[1]
        return app, server, f"http://127.0.0.1:{port}"

    @staticmethod
    def _stop_server(app: xdl_gui.AppState, server: Any) -> None:
        try:
            server.shutdown()
            server.server_close()
        finally:
            app.stop.set()

    @staticmethod
    def _http_json(
        url: str,
        *,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any], dict[str, str]]:
        req_headers = dict(headers or {})
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw), dict(resp.headers.items())
        except urllib.error.HTTPError as err:
            try:
                raw = err.read().decode("utf-8")
                return err.code, json.loads(raw), dict(err.headers.items())
            finally:
                err.close()

    def test_auth_enforcement_on_post_and_get_single_shortcut(self) -> None:
        app, server, base_url = self._start_server(require_auth=True)
        try:
            token = app.auth.get_shortcut_token(create=True)
            self.assertTrue(token)

            # 1) Unauthenticated requests rejected with 401
            code, payload, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/NASA/status/1800000000000000001"},
            )
            self.assertEqual(code, 401)
            self.assertFalse(payload["ok"])
            self.assertTrue(payload["authRequired"])

            code, payload, _ = self._http_json(
                f"{base_url}/api/shortcut/single?tweet_id=1800000000000000001",
                method="GET",
            )
            self.assertEqual(code, 401)
            self.assertFalse(payload["ok"])

            # Invalid token rejected with 401
            code, _, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/NASA/status/1800000000000000001"},
                headers={"X-XDL-Token": "wrong-token"},
            )
            self.assertEqual(code, 401)

            # 2) X-XDL-Token header accepted on POST and GET
            code, res_post, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/NASA/status/1800000000000000001"},
                headers={"X-XDL-Token": token},
            )
            self.assertEqual(code, 202)
            self.assertTrue(res_post["ok"])

            code, res_get, _ = self._http_json(
                f"{base_url}/api/shortcut/single?tweet_id=1800000000000000001",
                method="GET",
                headers={"X-XDL-Token": token},
            )
            self.assertEqual(code, 200)
            self.assertTrue(res_get["found"])
            self.assertEqual(res_get["status"], "queued")

            # 3) Authorization: Bearer header accepted on POST and GET
            code, res_post_b, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/NASA/status/1800000000000000002"},
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(code, 202)
            self.assertTrue(res_post_b["ok"])

            code, res_get_b, _ = self._http_json(
                f"{base_url}/api/shortcut/single?tweet_id=1800000000000000002",
                method="GET",
                headers={"Authorization": f"Bearer {token}"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(res_get_b["found"])

            # 4) Body token accepted on POST and query token accepted on GET
            code, res_post_body, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={
                    "url": "https://x.com/NASA/status/1800000000000000003",
                    "token": token,
                },
            )
            self.assertEqual(code, 202)
            self.assertTrue(res_post_body["ok"])

            q_tok = urllib.parse.quote(token)
            code, res_get_query, _ = self._http_json(
                f"{base_url}/api/shortcut/single?tweet_id=1800000000000000003&token={q_tok}",
                method="GET",
            )
            self.assertEqual(code, 200)
            self.assertTrue(res_get_query["found"])
            self.assertEqual(res_get_query["tweet_id"], "1800000000000000003")

            # 5) Admin session cookie accesses /api/shortcut/config with singlePath
            code, login_res, login_hdrs = self._http_json(
                f"{base_url}/api/auth/login",
                method="POST",
                body={"username": "admin", "password": "TestPass123!"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(login_res["ok"])
            set_cookie = login_hdrs.get("Set-Cookie", "")
            session_cookie = set_cookie.split(";", 1)[0]
            self.assertIn("xdl_session=", session_cookie)

            code, cfg_res, _ = self._http_json(
                f"{base_url}/api/shortcut/config",
                method="GET",
                headers={"Cookie": session_cookie},
            )
            self.assertEqual(code, 200)
            self.assertEqual(cfg_res["singlePath"], "/api/shortcut/single")
            self.assertEqual(cfg_res["token"], token)
        finally:
            self._stop_server(app, server)

    def test_post_single_validation_async_enqueue_dedup_and_stored_shortcut(self) -> None:
        app, server, base_url = self._start_server(require_auth=False)
        try:
            # 1) Invalid / profile / missing-id links return 400 with explicit error
            bad_urls = [
                "",
                "https://example.com/NASA/status/1800000000000000001",
                "https://x.com/NASA",
                "https://x.com/NASA/status/",
                "https://x.com/NASA/status/abc",
                "https://x.com/i/status/1800000000000000001",
            ]
            for bad in bad_urls:
                with self.subTest(bad_url=bad):
                    code, err_res, _ = self._http_json(
                        f"{base_url}/api/shortcut/single",
                        method="POST",
                        body={"url": bad},
                    )
                    self.assertEqual(code, 400)
                    self.assertFalse(err_res["ok"])
                    self.assertEqual(err_res["status"], "error")
                    self.assertTrue(err_res["error"])
                    self.assertTrue(err_res["message"])

            # 2) Valid URL with ?s=20 and /video/1 enqueues asynchronously (202)
            # without starting local GUI runner or adding to monitored accounts
            code, enq_res, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={
                    "url": "https://x.com/NASA/status/1899999999999999999/video/1?s=20",
                    "media_type": "video",
                    "durationChoice": "≤ 3 分钟",
                },
            )
            self.assertEqual(code, 202)
            self.assertTrue(enq_res["ok"])
            self.assertEqual(enq_res["tweet_id"], "1899999999999999999")
            self.assertEqual(enq_res["username"], "nasa")
            self.assertEqual(enq_res["status"], "queued")
            self.assertFalse(enq_res["already_exists"])
            self.assertIsNone(enq_res["drive_url"])
            self.assertEqual(enq_res["source"], "single")
            self.assertFalse(enq_res["monitored"])
            task_id = enq_res["task_id"]
            self.assertIsInstance(task_id, int)

            # Local GUI queue & runner remain untouched; no gui_state.json written
            self.assertFalse(app.running)
            self.assertEqual(app.queue, [])
            self.assertFalse(xdl_gui.STATE_FILE.exists())

            # Central SQLite DB has 1 source='single' task and 0 monitored accounts
            store = QueueStore(self.db_path)
            try:
                self.assertEqual(store.list_accounts(), [])
                task_row = store.get_tweet_task_by_tweet_id("1899999999999999999")
                self.assertIsNotNone(task_row)
                assert task_row is not None
                self.assertEqual(task_row["source"], "single")
                self.assertEqual(task_row["payload"].get("media_type"), "videos")
                self.assertEqual(task_row["payload"].get("max_duration"), 180)
                self.assertFalse(task_row["payload"].get("monitored", True))
            finally:
                store.close()

            # 3) Repeating the same tweet returns 200 with already_exists=True and same task_id
            code, dup_res, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://twitter.com/NASA/status/1899999999999999999?s=19"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(dup_res["ok"])
            self.assertTrue(dup_res["already_exists"])
            self.assertEqual(dup_res["task_id"], task_id)
            self.assertEqual(dup_res["source"], "single")
            self.assertFalse(dup_res["monitored"])

            # 4) Once completed_tweets has a verified Drive URL, repeat returns 200 stored with drive_url
            drive_url = "https://drive.google.com/file/d/drive_fid_1899/view"
            store = QueueStore(self.db_path)
            try:
                store.complete_tweet_task(
                    task_id,
                    drive_primary_url=drive_url,
                    files=[
                        {
                            "filename": "nasa_2026-12-17_1899999999999999999_01.mp4",
                            "file_id": "drive_fid_1899",
                            "web_view_link": drive_url,
                            "size_bytes": 4096,
                        }
                    ],
                    completed_by="altare",
                )
            finally:
                store.close()

            code, stored_res, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/NASA/status/1899999999999999999"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(stored_res["ok"])
            self.assertTrue(stored_res["already_exists"])
            self.assertEqual(stored_res["status"], "stored")
            self.assertEqual(stored_res["drive_url"], drive_url)
            self.assertEqual(len(stored_res["files"]), 1)
            self.assertFalse(stored_res["monitored"])
        finally:
            self._stop_server(app, server)

    def test_get_config_and_single_status_live_transitions(self) -> None:
        app, server, base_url = self._start_server(require_auth=False)
        try:
            # 1) /api/shortcut/config includes singlePath
            code, cfg_res, _ = self._http_json(f"{base_url}/api/shortcut/config")
            self.assertEqual(code, 200)
            self.assertEqual(cfg_res["singlePath"], "/api/shortcut/single")

            # 2) Query before DB exists returns not_found (and validates bad inputs with 400)
            code, bad_res, _ = self._http_json(f"{base_url}/api/shortcut/single?tweet_id=bad")
            self.assertEqual(code, 400)
            self.assertEqual(bad_res["status"], "error")

            code, nf_res, _ = self._http_json(
                f"{base_url}/api/shortcut/single?url=https://x.com/NASA/status/1800000000000000099"
            )
            self.assertEqual(code, 200)
            self.assertTrue(nf_res["ok"])
            self.assertFalse(nf_res["found"])
            self.assertEqual(nf_res["status"], "not_found")
            self.assertIsNone(nf_res["drive_url"])
            self.assertFalse(nf_res["monitored"])
            self.assertFalse(self.db_path.exists())

            # 3) Enqueue -> downloading -> stored with drive_url
            code, enq_res, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/NASA/status/1800000000000000099"},
            )
            self.assertEqual(code, 202)
            task_id = enq_res["task_id"]

            store = QueueStore(self.db_path)
            try:
                store._conn.execute(
                    "UPDATE tasks SET status = ?, assigned_node = ? WHERE id = ?",
                    (TaskStatus.DISPATCHED_ALTARE.value, "altare", task_id),
                )
                store._conn.commit()
            finally:
                store.close()

            code, live_res, _ = self._http_json(
                f"{base_url}/api/shortcut/single?tweet_id=1800000000000000099"
            )
            self.assertEqual(code, 200)
            self.assertTrue(live_res["found"])
            self.assertEqual(live_res["status"], "downloading")
            self.assertEqual(live_res["task_status"], TaskStatus.DISPATCHED_ALTARE.value)
            self.assertEqual(live_res["assigned_node"], "altare")
            self.assertIsNone(live_res["drive_url"])

            drive_url = "https://drive.google.com/file/d/drive_fid_0099/view"
            store = QueueStore(self.db_path)
            try:
                store.complete_tweet_task(
                    task_id,
                    drive_primary_url=drive_url,
                    files=[
                        {
                            "filename": "nasa_2026-12-17_1800000000000000099_01.jpg",
                            "file_id": "drive_fid_0099",
                            "web_view_link": drive_url,
                            "size_bytes": 2048,
                        }
                    ],
                    completed_by="altare",
                )
            finally:
                store.close()

            code, done_res, _ = self._http_json(
                f"{base_url}/api/shortcut/single?url=https://x.com/NASA/status/1800000000000000099"
            )
            self.assertEqual(code, 200)
            self.assertTrue(done_res["found"])
            self.assertEqual(done_res["status"], "stored")
            self.assertEqual(done_res["drive_url"], drive_url)
            self.assertEqual(len(done_res["files"]), 1)
        finally:
            self._stop_server(app, server)

    def test_snapshot_projection_and_negative_id_retries(self) -> None:
        app, server, base_url = self._start_server(require_auth=False)
        try:
            # Add one monitored account into app.queue to verify coexistence & distinction
            app.add_users(["monitored_acct"])
            self.assertEqual(len(app.queue), 1)
            self.assertEqual(app.queue[0]["taskKind"], "account")

            # Enqueue two single-tweet tasks via /api/shortcut/single
            _, r1, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/single_ok/status/1811111111111111111"},
            )
            _, r2, _ = self._http_json(
                f"{base_url}/api/shortcut/single",
                method="POST",
                body={"url": "https://x.com/single_err/status/1822222222222222222"},
            )
            tid_ok = r1["task_id"]
            tid_err = r2["task_id"]

            # Initial snapshot: both waiting, negative IDs, distinguishable from account
            snap = app.snapshot()
            self.assertEqual(len(app.queue), 1)
            self.assertEqual(snap["activeCount"], 0)
            self.assertEqual(len(snap["singleTasks"]), 2)
            by_qid = {it["queueTaskId"]: it for it in snap["singleTasks"]}
            self.assertEqual(by_qid[tid_ok]["id"], -tid_ok)
            self.assertEqual(by_qid[tid_ok]["status"], "waiting")
            self.assertEqual(by_qid[tid_ok]["progress"], 0)
            self.assertEqual(by_qid[tid_ok]["taskKind"], "tweet")
            self.assertEqual(by_qid[tid_ok]["taskScope"], "single")
            self.assertFalse(by_qid[tid_ok]["monitored"])
            self.assertTrue(by_qid[tid_ok]["centralQueue"])

            monitored_in_snap = [it for it in snap["queue"] if it.get("taskKind") == "account"]
            single_in_snap = [it for it in snap["queue"] if it.get("centralQueue")]
            self.assertEqual(len(monitored_in_snap), 1)
            self.assertEqual(len(single_in_snap), 2)

            # Transition tid_ok -> UPLOADING_SG1 (active, 80%) and tid_err -> DEAD_LETTER (failed)
            store = QueueStore(self.db_path)
            try:
                store._conn.execute(
                    "UPDATE tasks SET status = ?, assigned_node = ? WHERE id = ?",
                    (TaskStatus.UPLOADING_SG1.value, "flexus", tid_ok),
                )
                store._conn.execute(
                    """
                    UPDATE tasks
                       SET status = ?,
                           assigned_node = ?,
                           retry_count = 5,
                           max_retries = 5,
                           last_error_type = ?,
                           last_error = ?
                     WHERE id = ?
                    """,
                    (
                        TaskStatus.DEAD_LETTER.value,
                        "altare",
                        "NETWORK_ERROR",
                        "connection reset by peer",
                        tid_err,
                    ),
                )
                store._conn.commit()
            finally:
                store.close()

            code, state_res, _ = self._http_json(f"{base_url}/api/state")
            self.assertEqual(code, 200)
            # activeCount/busy belong only to local app.queue
            self.assertEqual(state_res["activeCount"], 0)
            by_qid = {it["queueTaskId"]: it for it in state_res["singleTasks"]}
            self.assertEqual(by_qid[tid_ok]["status"], "active")
            self.assertEqual(by_qid[tid_ok]["progress"], 80)
            self.assertEqual(by_qid[tid_ok]["assignedNode"], "flexus")

            self.assertEqual(by_qid[tid_err]["status"], "failed")
            self.assertEqual(by_qid[tid_err]["progress"], 0)
            self.assertEqual(by_qid[tid_err]["errorType"], "NETWORK_ERROR")
            self.assertIn("NETWORK_ERROR", by_qid[tid_err]["error"])

            # Retry tid_err via POST /api/retry-account with negative ID
            code, retry_acc_res, _ = self._http_json(
                f"{base_url}/api/retry-account",
                method="POST",
                body={"id": -tid_err, "user": "single_err"},
            )
            self.assertEqual(code, 200)
            self.assertTrue(retry_acc_res["ok"])
            self.assertEqual(retry_acc_res["queued"], 1)
            self.assertEqual(retry_acc_res["retriedCentral"], 1)
            requeued = next(it for it in retry_acc_res["state"]["singleTasks"] if it["queueTaskId"] == tid_err)
            self.assertEqual(requeued["status"], "waiting")
            self.assertEqual(requeued["queueStatus"], TaskStatus.PENDING_LIGHT.value)

            # Complete tid_ok -> done with driveUrl, and mark tid_err DEAD_LETTER again -> retry via /api/retry
            drive_url = "https://drive.google.com/file/d/drive_fid_ok/view"
            store = QueueStore(self.db_path)
            try:
                store.complete_tweet_task(
                    tid_ok,
                    drive_primary_url=drive_url,
                    files=[
                        {
                            "filename": "single_ok_2026-12-17_1811111111111111111_01.mp4",
                            "file_id": "drive_fid_ok",
                            "web_view_link": drive_url,
                            "size_bytes": 12345,
                        }
                    ],
                    completed_by="flexus",
                )
                store._conn.execute(
                    "UPDATE tasks SET status = ?, last_error_type = ?, last_error = ? WHERE id = ?",
                    (TaskStatus.DEAD_LETTER.value, "TIMEOUT", "timed out", tid_err),
                )
                store._conn.commit()
            finally:
                store.close()

            code, retry_res, _ = self._http_json(
                f"{base_url}/api/retry",
                method="POST",
                body={"ids": [-tid_err]},
            )
            self.assertEqual(code, 200)
            self.assertTrue(retry_res["ok"])
            self.assertEqual(retry_res["queued"], 1)
            self.assertEqual(retry_res["retriedCentral"], 1)

            by_qid = {it["queueTaskId"]: it for it in retry_res["state"]["singleTasks"]}
            self.assertEqual(by_qid[tid_ok]["status"], "done")
            self.assertEqual(by_qid[tid_ok]["progress"], 100)
            self.assertEqual(by_qid[tid_ok]["driveUrl"], drive_url)
            self.assertEqual(by_qid[tid_ok]["files"], 1)
            self.assertEqual(len(by_qid[tid_ok]["completedFiles"]), 1)
            self.assertEqual(by_qid[tid_err]["status"], "waiting")
        finally:
            self._stop_server(app, server)


if __name__ == "__main__":
    unittest.main()
