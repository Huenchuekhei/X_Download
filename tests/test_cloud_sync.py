import gc
import io
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import x_downloader as xdl
import xdl_gui


class CloudSyncOptimizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.xdl_home = self.base / "xdl_home"
        self.xdl_home.mkdir(parents=True, exist_ok=True)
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
        xdl.ensure_download_store()

        self.app = xdl_gui.AppState(
            state_file=xdl_gui.STATE_FILE,
            cloud_mode=False,
            require_auth=False,
            start_background=False,
        )
        self.app.update_settings({
            "output": str(self.downloads_dir),
            "cloudSyncEnabled": True,
            "cloudSyncDeleteLocal": True,
            "cloudSyncTarget": "gdrive:X_Download",
            "layout": "per-user",
        })

    def tearDown(self) -> None:
        self.app.stop.set()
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

    def _write_rclone_conf(self, *, root_folder_id: str = "") -> None:
        future_exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        token_json = json.dumps({"access_token": "tok_test", "expiry": future_exp})
        lines = [
            "[gdrive]",
            "type = drive",
            "scope = drive",
            f"token = {token_json}",
        ]
        if root_folder_id:
            lines.append(f"root_folder_id = {root_folder_id}")
        xdl_gui.RCLONE_CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_build_rclone_sync_cmd_drive_flags_and_root_override(self) -> None:
        cmd, used_override = self.app._build_rclone_sync_cmd(
            "rclone",
            "move",
            self.downloads_dir / "alice",
            "gdrive:X_Download/alice",
            "gdrive:X_Download",
            flat=False,
            delete_local=True,
            user_filter=None,
            is_drive=True,
            drive_root_folder_id="FOLDER_ROOT_123",
        )
        self.assertTrue(used_override)
        self.assertEqual(cmd[0:4], ["rclone", "move", str(self.downloads_dir / "alice"), "gdrive:alice"])
        self.assertIn("--drive-root-folder-id", cmd)
        self.assertEqual(cmd[cmd.index("--drive-root-folder-id") + 1], "FOLDER_ROOT_123")
        self.assertIn("--fast-list", cmd)
        self.assertEqual(cmd[cmd.index("--transfers") + 1], "3")
        self.assertEqual(cmd[cmd.index("--buffer-size") + 1], "8M")
        self.assertEqual(cmd[cmd.index("--drive-chunk-size") + 1], "32M")
        self.assertIn("--checksum", cmd)
        self.assertIn("--delete-empty-src-dirs", cmd)

        # Copy mode on non-Drive remote should omit Drive flags, --checksum, and --delete-empty-src-dirs
        cmd_s3, used_s3 = self.app._build_rclone_sync_cmd(
            "rclone",
            "copy",
            self.downloads_dir,
            "s3:bucket/X_Download",
            "s3:bucket/X_Download",
            flat=False,
            delete_local=False,
            user_filter=None,
            is_drive=False,
            drive_root_folder_id="SHOULD_NOT_USE",
            exclude_users=["bob"],
        )
        self.assertFalse(used_s3)
        self.assertEqual(cmd_s3[3], "s3:bucket/X_Download")
        self.assertNotIn("--drive-root-folder-id", cmd_s3)
        self.assertNotIn("--drive-chunk-size", cmd_s3)
        self.assertNotIn("--checksum", cmd_s3)
        self.assertNotIn("--delete-empty-src-dirs", cmd_s3)
        self.assertIn("bob/**", cmd_s3)
        self.assertIn("bob/", cmd_s3)

    def test_coalesced_multi_account_sync_runs_once_at_round_end(self) -> None:
        self.app.queue = [
            {"id": 1, "user": "alice", "status": "done"},
            {"id": 2, "user": "bob", "status": "waiting"},
            {"id": 3, "user": "carol", "status": "waiting"},
        ]
        calls: list[dict] = []
        done_event = threading.Event()

        def fake_sync_to_cloud(user=None, trigger="auto", exclude_users=None):
            calls.append({"user": user, "trigger": trigger, "exclude": exclude_users})
            done_event.set()
            return {"ok": True}

        with mock.patch.object(self.app, "sync_to_cloud", side_effect=fake_sync_to_cloud), \
             mock.patch("xdl_gui.shutil.disk_usage", return_value=SimpleNamespace(free=20 * 1024**3)):
            self.app._enqueue_auto_cloud_sync("alice")
            self.assertEqual(calls, [])

            self.app.queue[1]["status"] = "done"
            self.app._enqueue_auto_cloud_sync("bob")
            self.assertEqual(calls, [])

            self.app.queue[2]["status"] = "done"
            self.app._enqueue_auto_cloud_sync("carol")
            self.assertTrue(done_event.wait(timeout=2.0))

        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0]["user"])
        self.assertEqual(calls[0]["trigger"], "auto")

    def test_mid_round_disk_pressure_excludes_active_user(self) -> None:
        (self.downloads_dir / "alice").mkdir(parents=True, exist_ok=True)
        (self.downloads_dir / "charlie").mkdir(parents=True, exist_ok=True)
        (self.downloads_dir / "bob").mkdir(parents=True, exist_ok=True)
        self.app.queue = [
            {"id": 1, "user": "alice", "status": "done"},
            {"id": 2, "user": "charlie", "status": "done"},
            {"id": 3, "user": "bob", "status": "active"},
        ]
        self.app._pending_cloud_users.add("alice")
        calls: list[dict] = []
        done_event = threading.Event()

        def fake_sync_to_cloud(user=None, trigger="auto", exclude_users=None):
            calls.append({"user": user, "trigger": trigger, "exclude": exclude_users})
            done_event.set()
            return {"ok": True}

        with mock.patch.object(self.app, "sync_to_cloud", side_effect=fake_sync_to_cloud), \
             mock.patch("xdl_gui.shutil.disk_usage", return_value=SimpleNamespace(free=512 * 1024**2)):
            self.app._enqueue_auto_cloud_sync("charlie")
            self.assertTrue(done_event.wait(timeout=2.0))

        self.assertEqual(len(calls), 1)
        self.assertIsNone(calls[0]["user"])
        self.assertEqual(calls[0]["exclude"], ["bob"])

    def test_sync_to_cloud_incremental_reconcile_skips_unrelated_folders(self) -> None:
        self._write_rclone_conf()
        self.app.cloud_folder_url = "https://drive.google.com/drive/folders/ROOT_XDL_ID_01"
        self.app.cloud_folder_target = "gdrive:X_Download"
        self.app.cloud_user_folders = {
            "alice": "https://drive.google.com/drive/folders/ALICE_FID_01",
            "other": "https://drive.google.com/drive/folders/OTHER_FID_99",
        }

        fname = "alice_2026-11-30_1234567890123456_1.jpg"
        alice_dir = self.downloads_dir / "alice"
        alice_dir.mkdir(parents=True, exist_ok=True)
        media_file = alice_dir / fname
        media_file.write_bytes(b"fake-jpeg-bytes-12345")

        api_urls: list[str] = []
        popen_cmds: list[list[str]] = []

        class FakeProc:
            def __init__(self, cmd):
                self.stdout = io.StringIO(f"INFO  : {fname}: Copied (new)\n")
                # Simulate rclone move removing the local file
                if cmd[1] == "move":
                    media_file.unlink(missing_ok=True)

            def wait(self):
                return 0

        def fake_popen(cmd, **kwargs):
            popen_cmds.append(cmd)
            return FakeProc(cmd)

        def fake_subprocess_run(cmd, **kwargs):
            if "listremotes" in cmd:
                return SimpleNamespace(returncode=0, stdout="gdrive:\n", stderr="")
            raise AssertionError(f"Unexpected subprocess.run call: {cmd}")

        def fake_drive_api(remote_name, rclone_bin, url, **kwargs):
            api_urls.append(url)
            if "/about?" in url:
                return {"storageQuota": {"limit": "100000", "usage": "21"}}
            if "ALICE_FID_01" in url:
                return {
                    "files": [{
                        "id": "FILE_DRIVE_1",
                        "name": fname,
                        "mimeType": "image/jpeg",
                        "size": "21",
                        "createdTime": "2026-11-30T10:00:00Z",
                        "modifiedTime": "2026-11-30T10:00:00Z",
                        "parents": ["ALICE_FID_01"],
                        "webViewLink": "https://drive.google.com/file/d/FILE_DRIVE_1/view",
                        "thumbnailLink": "https://lh3.googleusercontent.com/test=s220",
                    }]
                }
            raise AssertionError(f"Unexpected Drive API URL: {url}")

        with mock.patch("xdl_gui.shutil.which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None), \
             mock.patch("xdl_gui.subprocess.run", side_effect=fake_subprocess_run), \
             mock.patch("xdl_gui.subprocess.Popen", side_effect=fake_popen), \
             mock.patch.object(self.app, "_drive_api_request", side_effect=fake_drive_api):
            result = self.app.sync_to_cloud(user="alice", trigger="auto")

        self.assertTrue(result["ok"])
        self.assertEqual(result["uploaded"], 1)
        self.assertEqual(result["synced"], 1)
        self.assertEqual(len(popen_cmds), 1)
        cmd = popen_cmds[0]
        self.assertEqual(cmd[3], "gdrive:alice")
        self.assertIn("--drive-root-folder-id", cmd)
        self.assertEqual(cmd[cmd.index("--drive-root-folder-id") + 1], "ROOT_XDL_ID_01")
        self.assertIn("--fast-list", cmd)
        self.assertIn("32M", cmd)

        # Ensure neither ROOT_XDL_ID_01 nor OTHER_FID_99 was scanned during incremental reconcile
        self.assertTrue(any("ALICE_FID_01" in u and fname in u for u in api_urls))
        self.assertFalse(any("OTHER_FID_99" in u for u in api_urls))
        self.assertFalse(any("ROOT_XDL_ID_01" in u for u in api_urls))

        row = xdl.get_media_row(username="alice", filename=fname)
        self.assertIsNotNone(row)
        self.assertTrue(row["cloudSynced"])
        self.assertTrue(row["localDeleted"])
        self.assertEqual(row["cloudFileId"], "FILE_DRIVE_1")

    def test_stale_root_folder_override_retries_without_override(self) -> None:
        self._write_rclone_conf()
        self.app.cloud_folder_url = "https://drive.google.com/drive/folders/STALE_ROOT_ID"
        self.app.cloud_folder_target = "gdrive:X_Download"

        fname = "alice_2026-11-30_1234567890123457_1.jpg"
        alice_dir = self.downloads_dir / "alice"
        alice_dir.mkdir(parents=True, exist_ok=True)
        (alice_dir / fname).write_bytes(b"fake-bytes")

        popen_cmds: list[list[str]] = []

        class RetryProc:
            def __init__(self, code, msg):
                self._code = code
                self.stdout = io.StringIO(msg)

            def wait(self):
                return self._code

        def fake_popen(cmd, **kwargs):
            popen_cmds.append(cmd)
            if "--drive-root-folder-id" in cmd:
                return RetryProc(1, "ERROR : directory not found (404)\n")
            return RetryProc(0, f"INFO  : {fname}: Copied (new)\n")

        with mock.patch("xdl_gui.shutil.which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None), \
             mock.patch("xdl_gui.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="gdrive:\n", stderr="")), \
             mock.patch("xdl_gui.subprocess.Popen", side_effect=fake_popen), \
             mock.patch.object(self.app, "_resolve_root_folder_url", return_value=""), \
             mock.patch.object(self.app, "_reconcile_cloud_index", return_value=([], 0)):
            result = self.app.sync_to_cloud(user="alice", trigger="auto")

        self.assertTrue(result["ok"])
        self.assertEqual(len(popen_cmds), 2)
        self.assertIn("--drive-root-folder-id", popen_cmds[0])
        self.assertNotIn("--drive-root-folder-id", popen_cmds[1])
        self.assertEqual(popen_cmds[1][3], "gdrive:X_Download/alice")

    def test_finish_round_flushes_pending_and_respects_custom_conf_root_id(self) -> None:
        self._write_rclone_conf(root_folder_id="CUSTOM_CONF_ROOT")
        self.app.cloud_folder_url = "https://drive.google.com/drive/folders/SHOULD_BE_SKIPPED"
        self.app.cloud_folder_target = "gdrive:X_Download"

        fname = "alice_2026-11-30_1234567890123458_1.jpg"
        alice_dir = self.downloads_dir / "alice"
        alice_dir.mkdir(parents=True, exist_ok=True)
        (alice_dir / fname).write_bytes(b"fake-bytes")

        # Verify custom root_folder_id in rclone.conf prevents --drive-root-folder-id override
        meta = self.app._get_rclone_remote_meta("gdrive")
        self.assertEqual(meta["root_folder_id"], "CUSTOM_CONF_ROOT")
        popen_cmds: list[list[str]] = []

        class OkProc:
            stdout = io.StringIO("")

            def wait(self):
                return 0

        with mock.patch("xdl_gui.shutil.which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None), \
             mock.patch("xdl_gui.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="gdrive:\n", stderr="")), \
             mock.patch("xdl_gui.subprocess.Popen", side_effect=lambda cmd, **kw: (popen_cmds.append(cmd), OkProc())[1]), \
             mock.patch.object(self.app, "_resolve_root_folder_url", return_value=""), \
             mock.patch.object(self.app, "_reconcile_cloud_index", return_value=([], 0)):
            self.app.sync_to_cloud(user="alice", trigger="auto")

        self.assertEqual(len(popen_cmds), 1)
        self.assertNotIn("--drive-root-folder-id", popen_cmds[0])
        self.assertEqual(popen_cmds[0][3], "gdrive:X_Download/alice")

        # Verify _finish_round flushes accumulated pending users even if last account had 0 new files
        self.app.queue = [
            {"id": 1, "user": "alice", "status": "done"},
            {"id": 2, "user": "bob", "status": "done"},
        ]
        self.app._pending_cloud_users.add("alice")
        flushed = threading.Event()
        seen: list[dict] = []

        def fake_sync(user=None, trigger="auto", exclude_users=None):
            seen.append({"user": user, "trigger": trigger})
            flushed.set()
            return {"ok": True}

        with mock.patch.object(self.app, "sync_to_cloud", side_effect=fake_sync):
            self.app._finish_round()
            self.assertTrue(flushed.wait(timeout=2.0))

        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]["user"], "alice")

    def test_full_reconcile_drive_lists_multiple_creator_folders_and_caches_urls(self) -> None:
        self._write_rclone_conf()
        self.app.cloud_folder_url = "https://drive.google.com/drive/folders/ROOT_XDL_ID_02"
        self.app.cloud_folder_target = "gdrive:X_Download"

        def fake_drive_api(remote_name, rclone_bin, url, **kwargs):
            if "/about?" in url:
                return {"storageQuota": {"limit": "100000", "usage": "200"}}
            if "mimeType+%3D+%27application%2Fvnd.google-apps.folder%27" in url:
                return {
                    "files": [
                        {"id": "FID_A", "name": "alice"},
                        {"id": "FID_B", "name": "bob"},
                    ]
                }
            if "FID_A" in url:
                return {
                    "files": [{
                        "id": "FILE_A1",
                        "name": "alice_2026-11-30_1234567890123451_1.jpg",
                        "mimeType": "image/jpeg",
                        "size": "100",
                        "createdTime": "2026-11-30T10:00:00Z",
                        "modifiedTime": "2026-11-30T10:00:00Z",
                        "parents": ["FID_A"],
                    }]
                }
            if "FID_B" in url:
                return {
                    "files": [{
                        "id": "FILE_B1",
                        "name": "bob_2026-11-30_1234567890123452_1.mp4",
                        "mimeType": "video/mp4",
                        "size": "200",
                        "createdTime": "2026-11-30T10:01:00Z",
                        "modifiedTime": "2026-11-30T10:01:00Z",
                        "parents": ["FID_B"],
                    }]
                }
            if "ROOT_XDL_ID_02" in url:
                return {"files": []}
            raise AssertionError(f"Unexpected URL: {url}")

        with mock.patch.object(self.app, "_drive_api_request", side_effect=fake_drive_api):
            entries, updated = self.app._reconcile_cloud_index_drive(
                "gdrive", "/usr/bin/rclone", "gdrive:X_Download", self.downloads_dir
            )

        self.assertEqual(len(entries), 2)
        self.assertEqual(updated, 2)
        self.assertEqual(
            self.app.cloud_user_folders.get("alice"),
            "https://drive.google.com/drive/folders/FID_A",
        )
        self.assertEqual(
            self.app.cloud_user_folders.get("bob"),
            "https://drive.google.com/drive/folders/FID_B",
        )


if __name__ == "__main__":
    unittest.main()
