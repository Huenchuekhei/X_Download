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

    def _write_rclone_conf(self, *, root_folder_id: str = "", client_id: str = "") -> None:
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
        if client_id:
            lines.append(f"client_id = {client_id}")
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
            ram_mb=4096,
        )
        self.assertTrue(used_override)
        self.assertEqual(cmd[0:4], ["rclone", "move", str(self.downloads_dir / "alice"), "gdrive:alice"])
        self.assertIn("--drive-root-folder-id", cmd)
        self.assertEqual(cmd[cmd.index("--drive-root-folder-id") + 1], "FOLDER_ROOT_123")
        self.assertIn("--fast-list", cmd)
        self.assertEqual(cmd[cmd.index("--transfers") + 1], "3")
        self.assertEqual(cmd[cmd.index("--checkers") + 1], "6")
        self.assertEqual(cmd[cmd.index("--buffer-size") + 1], "8M")
        self.assertEqual(cmd[cmd.index("--drive-chunk-size") + 1], "32M")
        self.assertEqual(cmd[cmd.index("--drive-pacer-min-sleep") + 1], "10ms")
        self.assertEqual(cmd[cmd.index("--drive-pacer-burst") + 1], "200")
        self.assertIn("--order-by", cmd)
        self.assertIn("--use-json-log", cmd)
        self.assertIn("--stats=1s", cmd)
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
            ram_mb=4096,
        )
        self.assertFalse(used_s3)
        self.assertEqual(cmd_s3[3], "s3:bucket/X_Download")
        self.assertNotIn("--drive-root-folder-id", cmd_s3)
        self.assertNotIn("--drive-chunk-size", cmd_s3)
        self.assertNotIn("--drive-pacer-min-sleep", cmd_s3)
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
             mock.patch("xdl_gui._detect_system_ram_mb", return_value=4096), \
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
        self.assertEqual(cmd[cmd.index("--transfers") + 1], "3")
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

    def test_speed_profiles_and_low_memory_cap(self) -> None:
        cons = xdl_gui._resolve_cloud_sync_tuning("conservative", ram_mb=4096)
        self.assertEqual(cons["transfers"], 2)
        self.assertEqual(cons["drive_chunk_size"], "16M")
        self.assertFalse(cons["memoryCapped"])

        bal = xdl_gui._resolve_cloud_sync_tuning("balanced", ram_mb=4096)
        self.assertEqual(bal["transfers"], 3)
        self.assertEqual(bal["checkers"], 6)
        self.assertEqual(bal["buffer_size"], "8M")
        self.assertEqual(bal["drive_chunk_size"], "32M")
        self.assertEqual(bal["pacer_min_sleep"], "10ms")
        self.assertFalse(bal["memoryCapped"])

        fast = xdl_gui._resolve_cloud_sync_tuning("fast", ram_mb=8192)
        self.assertEqual(fast["transfers"], 6)
        self.assertEqual(fast["checkers"], 12)
        self.assertEqual(fast["drive_chunk_size"], "128M")
        self.assertFalse(fast["memoryCapped"])

        # Systemd 900M cgroup limit on a 4G host: balanced fits natively, fast caps down safely
        bal_900 = xdl_gui._resolve_cloud_sync_tuning("balanced", ram_mb=4096, cgroup_mb=900)
        self.assertEqual(bal_900["ramMb"], 900)
        self.assertEqual(bal_900["cgroupLimitMb"], 900)
        self.assertFalse(bal_900["memoryCapped"])
        self.assertEqual(bal_900["transfers"], 3)
        self.assertEqual(bal_900["drive_chunk_size"], "32M")

        fast_900 = xdl_gui._resolve_cloud_sync_tuning("fast", ram_mb=4096, cgroup_mb=900)
        self.assertTrue(fast_900["memoryCapped"])
        self.assertEqual(fast_900["transfers"], 3)
        self.assertEqual(fast_900["checkers"], 6)
        self.assertEqual(fast_900["buffer_size"], "8M")
        self.assertEqual(fast_900["drive_chunk_size"], "32M")

        # Ultra-low (< 640M) caps even balanced down to conservative
        bal_512 = xdl_gui._resolve_cloud_sync_tuning("balanced", ram_mb=512)
        self.assertTrue(bal_512["memoryCapped"])
        self.assertEqual(bal_512["transfers"], 2)
        self.assertEqual(bal_512["drive_chunk_size"], "16M")

        # Mid-tier (2G) caps fast to 4/64M
        fast_2g = xdl_gui._resolve_cloud_sync_tuning("fast", ram_mb=2048)
        self.assertTrue(fast_2g["memoryCapped"])
        self.assertEqual(fast_2g["transfers"], 4)
        self.assertEqual(fast_2g["drive_chunk_size"], "64M")

    def test_systemd_cgroup_900m_memory_limit_detection(self) -> None:
        cg_root = self.base / "sys_cgroup"
        unit_dir = cg_root / "system.slice" / "xdl.service"
        unit_dir.mkdir(parents=True, exist_ok=True)
        proc_cg = self.base / "proc_cgroup"
        proc_cg.write_text("0::/system.slice/xdl.service\n", encoding="utf-8")

        # cgroup v2 memory.max = 900 MiB
        (unit_dir / "memory.max").write_text(str(900 * 1024 * 1024), encoding="utf-8")
        self.assertEqual(xdl_gui._detect_cgroup_ram_limit_mb(proc_cg, cg_root), 900)

        # cgroup v2 memory.max = max, memory.high = 900 MiB
        (unit_dir / "memory.max").write_text("max\n", encoding="utf-8")
        (unit_dir / "memory.high").write_text(str(900 * 1024 * 1024), encoding="utf-8")
        self.assertEqual(xdl_gui._detect_cgroup_ram_limit_mb(proc_cg, cg_root), 900)

        # cgroup v1 unlimited sentinel ignored, then 900 MiB respected
        v1_dir = cg_root / "memory" / "system.slice" / "xdl.service"
        v1_dir.mkdir(parents=True, exist_ok=True)
        proc_cg.write_text("4:memory:/system.slice/xdl.service\n", encoding="utf-8")
        (v1_dir / "memory.limit_in_bytes").write_text("9223372036854771712\n", encoding="utf-8")
        self.assertEqual(xdl_gui._detect_cgroup_ram_limit_mb(proc_cg, cg_root), 0)

        (v1_dir / "memory.limit_in_bytes").write_text(str(900 * 1024 * 1024), encoding="utf-8")
        self.assertEqual(xdl_gui._detect_cgroup_ram_limit_mb(proc_cg, cg_root), 900)

        # End-to-end effective RAM detection takes min(host, cgroup)
        saved_sys = xdl_gui._CACHED_SYSTEM_RAM_MB
        saved_cg = xdl_gui._CACHED_CGROUP_RAM_MB
        try:
            xdl_gui._CACHED_SYSTEM_RAM_MB = None
            xdl_gui._CACHED_CGROUP_RAM_MB = None
            with mock.patch("xdl_gui._detect_host_ram_mb", return_value=2048), \
                 mock.patch("xdl_gui._detect_cgroup_ram_limit_mb", return_value=900):
                self.assertEqual(xdl_gui._detect_system_ram_mb(), 900)
                tuning = xdl_gui._resolve_cloud_sync_tuning("fast")
                self.assertEqual(tuning["ramMb"], 900)
                self.assertEqual(tuning["cgroupLimitMb"], 900)
                self.assertTrue(tuning["memoryCapped"])
                self.assertEqual(tuning["transfers"], 3)
                self.assertEqual(tuning["drive_chunk_size"], "32M")
        finally:
            xdl_gui._CACHED_SYSTEM_RAM_MB = saved_sys
            xdl_gui._CACHED_CGROUP_RAM_MB = saved_cg

    def test_multi_user_batch_uses_targeted_filter_and_retry_uses_files_from_no_traverse(self) -> None:
        cmd_batch, _ = self.app._build_rclone_sync_cmd(
            "rclone",
            "move",
            self.downloads_dir,
            "gdrive:X_Download",
            "gdrive:X_Download",
            flat=False,
            delete_local=True,
            user_filter=None,
            is_drive=True,
            include_users=["alice", "bob"],
            ram_mb=4096,
        )
        self.assertNotIn("--fast-list", cmd_batch)
        self.assertIn("+ /alice/**", cmd_batch)
        self.assertIn("+ /bob/**", cmd_batch)

        retry_list = self.base / "retry.txt"
        retry_list.write_text("alice/a.jpg\n", encoding="utf-8")
        cmd_retry, _ = self.app._build_rclone_sync_cmd(
            "rclone",
            "move",
            self.downloads_dir,
            "gdrive:X_Download",
            "gdrive:X_Download",
            flat=False,
            delete_local=True,
            user_filter=None,
            is_drive=True,
            files_from=retry_list,
            no_traverse=True,
            ram_mb=4096,
        )
        self.assertNotIn("--fast-list", cmd_retry)
        self.assertIn("--no-traverse", cmd_retry)
        self.assertIn("--files-from-raw", cmd_retry)
        self.assertNotIn("--exclude", cmd_retry)

    def test_rclone_json_progress_parsing_updates_live_state(self) -> None:
        self._write_rclone_conf()
        self.app.cloud_folder_url = "https://drive.google.com/drive/folders/ROOT_ID_JSON"
        fname = "alice_2026-11-30_2234567890123456_1.mp4"
        alice_dir = self.downloads_dir / "alice"
        alice_dir.mkdir(parents=True, exist_ok=True)
        media_file = alice_dir / fname
        media_file.write_bytes(b"x" * 1024)

        observed_progress: list[dict] = []
        json_stats_line = json.dumps({
            "level": "notice",
            "msg": "stats",
            "stats": {
                "bytes": 512,
                "totalBytes": 1024,
                "speed": 2048.0,
                "eta": 1,
                "transfers": 0,
                "totalTransfers": 1,
                "errors": 0,
                "transferring": [{
                    "name": fname,
                    "bytes": 512,
                    "size": 1024,
                    "percentage": 50,
                    "speedAvg": 2048.0,
                    "eta": 1,
                }],
            },
        })
        json_ok_line = json.dumps({
            "level": "info",
            "object": fname,
            "size": 1024,
            "msg": "Moved (server-side or local)",
        })

        class StreamProc:
            def __init__(self, app_ref):
                self._app = app_ref
                self._lines = [json_stats_line + "\n", json_ok_line + "\n"]

            @property
            def stdout(self):
                for ln in self._lines:
                    yield ln
                    # Snapshot progress right after stats line is processed
                    with self._app.lock:
                        observed_progress.append(dict(self._app.cloud_sync_progress))

            def wait(self):
                media_file.unlink(missing_ok=True)
                return 0

        with mock.patch("xdl_gui.shutil.which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None), \
             mock.patch("xdl_gui.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="gdrive:\n", stderr="")), \
             mock.patch("xdl_gui.subprocess.Popen", side_effect=lambda *a, **kw: StreamProc(self.app)), \
             mock.patch.object(self.app, "_reconcile_cloud_index", return_value=([], 0)):
            res = self.app.sync_to_cloud(user="alice", trigger="manual")

        self.assertTrue(res["ok"])
        self.assertTrue(observed_progress)
        first_snap = observed_progress[0]
        self.assertEqual(first_snap["phase"], "uploading")
        self.assertEqual(first_snap["percent"], 50.0)
        self.assertEqual(first_snap["speedBps"], 2048.0)
        self.assertEqual(first_snap["etaSec"], 1)
        self.assertEqual(len(first_snap["activeTransfers"]), 1)
        self.assertEqual(first_snap["activeTransfers"][0]["name"], fname)
        self.assertFalse(self.app.cloud_sync_progress["active"])

    def test_partial_failure_still_reconciles_succeeded_and_tracks_and_retries_failed_file(self) -> None:
        self._write_rclone_conf()
        self.app.cloud_folder_url = "https://drive.google.com/drive/folders/ROOT_PARTIAL_01"
        self.app.cloud_user_folders = {"alice": "https://drive.google.com/drive/folders/ALICE_P01"}

        alice_dir = self.downloads_dir / "alice"
        alice_dir.mkdir(parents=True, exist_ok=True)
        ok_name = "alice_2026-11-30_3234567890123451_1.jpg"
        fail_name = "alice_2026-11-30_3234567890123452_1.mp4"
        ok_file = alice_dir / ok_name
        fail_file = alice_dir / fail_name
        ok_file.write_bytes(b"ok-bytes")
        fail_file.write_bytes(b"fail-bytes")

        reconciled_expected: list[dict] = []

        class PartialProc:
            def __init__(self):
                self.stdout = io.StringIO(
                    json.dumps({"level": "info", "object": ok_name, "size": 8, "msg": "Copied (new)"}) + "\n"
                    + json.dumps({"level": "error", "object": fail_name, "msg": "googleapi: Error 403: User rate limit exceeded., userRateLimitExceeded"}) + "\n"
                )
                ok_file.unlink(missing_ok=True)

            def wait(self):
                return 1

        def fake_reconcile(rclone_bin, target, output_root, user=None, remote_dest=None, *, expected_files_by_user=None, progress_cb=None):
            reconciled_expected.append(dict(expected_files_by_user or {}))
            entries = [{
                "username": "alice",
                "filename": ok_name,
                "cloudFileId": "FID_OK_1",
                "cloudUrl": "https://drive.google.com/file/d/FID_OK_1/view",
                "cloudRemote": f"{target}/alice/{ok_name}",
                "localDeleted": True,
                "size": 8,
                "downloadedAt": "2026-11-30 10:00:00",
                "localPath": str(ok_file),
            }]
            updated = xdl.mark_media_cloud_synced(entries)
            return entries, updated

        with mock.patch("xdl_gui.shutil.which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None), \
             mock.patch("xdl_gui.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="gdrive:\n", stderr="")), \
             mock.patch("xdl_gui.subprocess.Popen", side_effect=lambda *a, **kw: PartialProc()), \
             mock.patch.object(self.app, "_reconcile_cloud_index", side_effect=fake_reconcile):
            res = self.app.sync_to_cloud(user="alice", trigger="manual")

        self.assertFalse(res["ok"])
        self.assertTrue(res["partial"])
        self.assertEqual(res["uploaded"], 1)
        self.assertEqual(res["failed"], 1)
        self.assertEqual(res["rateLimitHits"], 1)
        self.assertEqual(self.app.cloud_last_sync["status"], "partial")
        # Succeeded file MUST be reconciled despite rc_code == 1
        self.assertEqual(reconciled_expected, [{"alice": {ok_name}}])
        ok_row = xdl.get_media_row(username="alice", filename=ok_name)
        self.assertIsNotNone(ok_row)
        self.assertTrue(ok_row["cloudSynced"])

        # Failed file MUST be tracked with classified reason
        self.assertEqual(len(self.app.cloud_sync_failures), 1)
        rec = self.app.cloud_sync_failures[0]
        self.assertEqual(rec["filename"], fail_name)
        self.assertEqual(rec["user"], "alice")
        self.assertEqual(rec["reason"], "rate_limit")

        # Now retry the failed file and verify automatic resolution
        retry_cmds: list[list[str]] = []

        class RetrySuccessProc:
            def __init__(self, cmd):
                retry_cmds.append(cmd)
                self.stdout = io.StringIO(
                    json.dumps({"level": "info", "object": f"alice/{fail_name}", "size": 10, "msg": "Moved"}) + "\n"
                )
                fail_file.unlink(missing_ok=True)

            def wait(self):
                return 0

        with mock.patch("xdl_gui.shutil.which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None), \
             mock.patch("xdl_gui.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="gdrive:\n", stderr="")), \
             mock.patch("xdl_gui.subprocess.Popen", side_effect=lambda cmd, **kw: RetrySuccessProc(cmd)), \
             mock.patch.object(self.app, "_reconcile_cloud_index", return_value=([{
                 "username": "alice",
                 "filename": fail_name,
                 "cloudFileId": "FID_FAIL_RESOLVED",
             }], 1)):
            retry_res = self.app.retry_cloud_sync_failures([rec["id"]])

        self.assertTrue(retry_res["ok"])
        self.assertEqual(len(retry_cmds), 1)
        self.assertIn("--files-from-raw", retry_cmds[0])
        self.assertIn("--no-traverse", retry_cmds[0])
        self.assertEqual(self.app.cloud_sync_failures, [])

    def test_transient_rclone_retry_error_cleared_when_file_later_succeeds(self) -> None:
        self._write_rclone_conf()
        self.app.cloud_folder_url = "https://drive.google.com/drive/folders/ROOT_TRANSIENT"
        fname = "alice_2026-11-30_4234567890123456_1.jpg"
        alice_dir = self.downloads_dir / "alice"
        alice_dir.mkdir(parents=True, exist_ok=True)
        media_file = alice_dir / fname
        media_file.write_bytes(b"transient-ok")

        class TransientProc:
            def __init__(self):
                self.stdout = io.StringIO(
                    json.dumps({"level": "error", "object": fname, "msg": "EOF temporary error"}) + "\n"
                    + json.dumps({"level": "info", "object": fname, "size": 12, "msg": "Copied (new)"}) + "\n"
                )
                media_file.unlink(missing_ok=True)

            def wait(self):
                return 0

        with mock.patch("xdl_gui.shutil.which", side_effect=lambda name: "/usr/bin/rclone" if name == "rclone" else None), \
             mock.patch("xdl_gui.subprocess.run", return_value=SimpleNamespace(returncode=0, stdout="gdrive:\n", stderr="")), \
             mock.patch("xdl_gui.subprocess.Popen", side_effect=lambda *a, **kw: TransientProc()), \
             mock.patch.object(self.app, "_reconcile_cloud_index", return_value=([], 0)):
            res = self.app.sync_to_cloud(user="alice", trigger="manual")

        self.assertTrue(res["ok"])
        self.assertEqual(self.app.cloud_sync_failures, [])

    def test_custom_client_id_detection(self) -> None:
        self._write_rclone_conf()
        snap_default = self.app.env_snapshot()["cloudSync"]
        self.assertFalse(snap_default["hasCustomClientId"])

        self._write_rclone_conf(client_id="123456-abc.apps.googleusercontent.com")
        snap_custom = self.app.env_snapshot()["cloudSync"]
        self.assertTrue(snap_custom["hasCustomClientId"])

    def test_parallel_ensure_thumbs_progress_callback(self) -> None:
        p1 = self.downloads_dir / "alice" / "alice_2026-11-30_5234567890123451_1.jpg"
        p2 = self.downloads_dir / "alice" / "alice_2026-11-30_5234567890123452_1.jpg"
        p1.parent.mkdir(parents=True, exist_ok=True)
        p1.write_bytes(b"1")
        p2.write_bytes(b"2")

        events: list[tuple[int, int, str]] = []
        with mock.patch("x_downloader.thumb_path_for_key", return_value=None), \
             mock.patch("x_downloader.generate_thumbnail", side_effect=lambda src, key: Path(str(src) + ".webp")):
            ready = xdl.ensure_thumbs_for_paths(
                [p1, p2],
                username="alice",
                max_workers=2,
                progress_cb=lambda done, total, name: events.append((done, total, name)),
            )

        self.assertEqual(ready, 2)
        self.assertEqual(events[0], (0, 2, ""))
        self.assertEqual(events[-1][0], 2)
        self.assertEqual(events[-1][1], 2)


if __name__ == "__main__":
    unittest.main()
