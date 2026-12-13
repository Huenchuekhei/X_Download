from __future__ import annotations

import errno
import gc
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import x_downloader as xdl
import xdl_gui

GIB = 1024 ** 3


class DiskBackpressureAndFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.xdl_home = self.base / "xdl_home"
        self.xdl_home.mkdir(parents=True, exist_ok=True)
        self.downloads_dir = self.base / "downloads"
        self.downloads_dir.mkdir(parents=True, exist_ok=True)
        self.cookies_file = self.xdl_home / "cookies.txt"
        self.cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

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
            "cookiesSource": "file",
            "cookies": str(self.cookies_file),
            "cloudSyncEnabled": True,
            "cloudSyncDeleteLocal": True,
            "cloudSyncTarget": "gdrive:X_Download",
            "layout": "per-user",
            "diskReserveGb": 3.0,
            "diskReservePercent": 10,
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

    @staticmethod
    def _disk_usage_tuple(total_gb: float, free_gb: float):
        total = int(total_gb * GIB)
        free = int(free_gb * GIB)
        used = max(0, total - free)
        return shutil._ntuple_diskusage(total, used, free)

    def _write_rclone_conf(self) -> None:
        future_exp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
        token_json = json.dumps({"access_token": "tok_test", "expiry": future_exp})
        xdl_gui.RCLONE_CONFIG_FILE.write_text(
            "\n".join([
                "[gdrive]",
                "type = drive",
                "scope = drive",
                f"token = {token_json}",
                "root_folder_id = root_test_123",
            ]) + "\n",
            encoding="utf-8",
        )

    # 1. Classification tests
    def test_classify_reason_covers_disk_full_suspended_not_found_and_config_error(self) -> None:
        reason, note = xdl_gui.classify_reason([
            "无法创建输出目录: [Errno 28] No space left on device"
        ])
        self.assertEqual(reason, "disk_full")
        self.assertIn("No space left on device", note)
        self.assertEqual(xdl_gui.REASON_LABELS["disk_full"], "磁盘空间不足")

        reason, _ = xdl_gui.classify_reason([
            "sqlite3.OperationalError: database or disk is full"
        ])
        self.assertEqual(reason, "disk_full")

        reason, _ = xdl_gui.classify_reason([
            "[twitter][error] User 'foo' is suspended (User is suspended)"
        ])
        self.assertEqual(reason, "account_suspended")
        self.assertEqual(xdl_gui.REASON_LABELS["account_suspended"], "账号已停用")

        reason, _ = xdl_gui.classify_reason([
            "[twitter][error] Requested user could not be found"
        ])
        self.assertEqual(reason, "account_not_found")
        self.assertEqual(xdl_gui.REASON_LABELS["account_not_found"], "账号不存在或不可见")

        reason, _ = xdl_gui.classify_reason([
            "Cookie 文件不存在: /opt/X_Download/data/cookies.txt"
        ])
        self.assertEqual(reason, "config_error")
        self.assertEqual(xdl_gui.REASON_LABELS["config_error"], "本地配置错误")

    def test_mkdir_enospc_and_permission_error_not_classified_as_forbidden(self) -> None:
        with self.app.lock:
            self.app.queue = [{
                "id": 1,
                "user": "alice",
                "status": "active",
                "round": 1,
                "tries": 1,
            }]
            settings = dict(self.app.settings)

        # Case A: mkdir raises ENOSPC -> paused_disk_full, failure reason=disk_full, tries=0
        with (
            mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 10)),
            mock.patch("pathlib.Path.mkdir", side_effect=OSError(errno.ENOSPC, "No space left on device")),
            mock.patch.object(self.app, "_trigger_disk_pressure_sync_locked"),
        ):
            ok, fails, stats = self.app._run_gallery(1, "alice", "https://x.com/alice", settings, False)
        self.assertFalse(ok)
        self.assertTrue(stats.get("diskPaused"))
        self.assertEqual(fails, [])
        with self.app.lock:
            self.assertTrue(self.app.disk_paused)
            self.assertEqual(self.app.queue[0]["status"], "paused_disk_full")
            self.assertTrue(any(f.get("reason") == "disk_full" and f.get("tries") == 0 for f in self.app.failures))
            self.assertFalse(any(f.get("reason") == "forbidden" for f in self.app.failures))

        # Case B: mkdir raises PermissionError -> config_error, NOT forbidden
        with self.app.lock:
            self.app.disk_paused = False
            self.app.failures.clear()
            self.app.queue = [{
                "id": 2,
                "user": "bob",
                "status": "active",
                "round": 1,
                "tries": 1,
            }]
        with (
            mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 10)),
            mock.patch("pathlib.Path.mkdir", side_effect=PermissionError(errno.EACCES, "Permission denied")),
        ):
            ok2, fails2, _ = self.app._run_gallery(2, "bob", "https://x.com/bob", settings, False)
        self.assertFalse(ok2)
        self.assertEqual(len(fails2), 1)
        self.assertEqual(fails2[0]["reason"], "config_error")
        self.assertNotEqual(fails2[0]["reason"], "forbidden")

    def test_sqlite_disk_full_in_run_item_safe_records_visible_disk_full_failure(self) -> None:
        with self.app.lock:
            self.app.running = True
            self.app.queue = [{
                "id": 206,
                "user": "linsivvi303",
                "status": "active",
                "round": 68,
                "tries": 1,
            }]
            settings = dict(self.app.settings)

        with (
            mock.patch.object(
                self.app,
                "_run_item",
                side_effect=sqlite3.OperationalError("database or disk is full"),
            ),
            mock.patch.object(self.app, "_trigger_disk_pressure_sync_locked") as trig_mock,
        ):
            self.app._run_item_safe(206, "linsivvi303", [], settings)

        trig_mock.assert_called()
        with self.app.lock:
            self.assertTrue(self.app.disk_paused)
            item = next(i for i in self.app.queue if i["id"] == 206)
            self.assertEqual(item["status"], "paused_disk_full")
            self.assertEqual(item["tries"], 1)  # disk_full pause does not consume tries
            self.assertTrue(item.get("resumeFullScan"))
            df_fails = [f for f in self.app.failures if f.get("user") == "linsivvi303"]
            self.assertEqual(len(df_fails), 1)
            self.assertEqual(df_fails[0]["reason"], "disk_full")
            self.assertEqual(df_fails[0]["tries"], 0)
            self.assertIn("database or disk is full", df_fails[0]["note"])

    # 2. Safe migration of legacy gui_state.json
    def test_legacy_state_migration_preserves_metadata_backfills_internal_error_and_is_idempotent(self) -> None:
        raw_state = {
            "round": 68,
            "running": False,
            "settings": {
                "output": str(self.downloads_dir),
                "cookies": str(self.cookies_file),
                "concurrency": 2,
                "limit": 0,
                "cloudSyncEnabled": True,
                "cloudSyncDeleteLocal": True,
                "cloudSyncTarget": "gdrive:X_Download",
            },
            "queue": [
                {"id": 12, "user": "sstyssyl", "status": "done", "round": 68, "tries": 1},
                {"id": 14, "user": "acct_df", "status": "failed", "round": 68, "tries": 2, "error": "forbidden"},
                {"id": 206, "user": "linsivvi303", "status": "failed", "round": 68, "tries": 1, "error": "内部错误: database or disk is full"},
                {"id": 300, "user": "susp_u", "status": "failed", "round": 68, "tries": 1, "error": "User is suspended"},
                {"id": 301, "user": "miss_u", "status": "failed", "round": 68, "tries": 1, "error": "Requested user could not be found"},
            ],
            "failures": [
                {
                    "id": 12,
                    "user": "sstyssyl",
                    "ownerId": 12,
                    "round": 68,
                    "reason": "forbidden",
                    "note": "无法创建输出目录: [Errno 28] No space left on device",
                    "tries": 2,
                    "status": "done",
                },
                {
                    "id": 14,
                    "user": "acct_df",
                    "ownerId": 14,
                    "round": 68,
                    "reason": "forbidden",
                    "note": "无法创建输出目录: [Errno 28] No space left on device",
                    "tries": 2,
                    "status": "queued",
                },
                {
                    "id": 1,
                    "user": "susp_u",
                    "ownerId": 300,
                    "round": 68,
                    "reason": "notfound",
                    "note": "User is suspended",
                    "tries": 1,
                    "status": "failed",
                },
                {
                    "id": 2,
                    "user": "miss_u",
                    "ownerId": 301,
                    "round": 68,
                    "reason": "notfound",
                    "note": "Requested user could not be found",
                    "tries": 1,
                    "status": "failed",
                },
            ],
        }
        xdl_gui.STATE_FILE.write_text(json.dumps(raw_state, ensure_ascii=False), encoding="utf-8")

        with mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 24)):
            migrated_app = xdl_gui.AppState(
                state_file=xdl_gui.STATE_FILE,
                cloud_mode=False,
                require_auth=False,
                start_background=False,
            )
        try:
            with mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 24)):
                snap = migrated_app.snapshot()

            bak_path = Path(str(xdl_gui.STATE_FILE) + ".bak")
            self.assertTrue(bak_path.exists())

            fails_by_user = {f["user"]: f for f in snap["failures"]}
            self.assertEqual(fails_by_user["sstyssyl"]["reason"], "disk_full")
            self.assertEqual(fails_by_user["sstyssyl"]["status"], "done")
            self.assertEqual(fails_by_user["sstyssyl"]["tries"], 0)
            self.assertIn("No space left on device", fails_by_user["sstyssyl"]["note"])

            self.assertEqual(fails_by_user["acct_df"]["reason"], "disk_full")
            self.assertEqual(fails_by_user["acct_df"]["status"], "failed")
            self.assertEqual(fails_by_user["acct_df"]["tries"], 0)
            self.assertEqual(fails_by_user["acct_df"]["ownerId"], 14)

            self.assertEqual(fails_by_user["susp_u"]["reason"], "account_suspended")
            self.assertEqual(fails_by_user["miss_u"]["reason"], "account_not_found")

            # Internal SQLite disk full queue item backfilled as visible disk_full failure
            self.assertIn("linsivvi303", fails_by_user)
            self.assertEqual(fails_by_user["linsivvi303"]["reason"], "disk_full")
            self.assertEqual(fails_by_user["linsivvi303"]["tries"], 0)

            item_206 = next(i for i in migrated_app.queue if i["id"] == 206)
            self.assertTrue(item_206.get("resumeFullScan"))

            # pendingFailureCount must exclude 'done' (sstyssyl), leaving 4 unresolved
            self.assertEqual(snap["pendingFailureCount"], 4)

            # Idempotency check on second load
            with mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 24)):
                reloaded = xdl_gui.AppState(
                    state_file=xdl_gui.STATE_FILE,
                    cloud_mode=False,
                    require_auth=False,
                    start_background=False,
                )
            try:
                self.assertEqual(len(reloaded.failures), len(migrated_app.failures))
                self.assertEqual(len(reloaded.queue), len(migrated_app.queue))
            finally:
                reloaded.stop.set()
        finally:
            migrated_app.stop.set()

    # 3. Pre-launch disk backpressure
    def test_prelaunch_low_disk_refuses_launch_pauses_queue_and_triggers_sync(self) -> None:
        with self.app.lock:
            self.app.running = True
            self.app.queue = [
                {"id": 1, "user": "alice", "status": "waiting", "round": 1, "tries": 0}
            ]

        with (
            mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 2.0)),
            mock.patch.object(self.app, "_launch") as launch_mock,
            mock.patch.object(self.app, "_finish_round") as finish_mock,
            mock.patch.object(self.app, "_trigger_disk_pressure_sync_locked") as trig_mock,
        ):
            self.app._scheduler_tick()

        launch_mock.assert_not_called()
        finish_mock.assert_not_called()
        trig_mock.assert_called()
        with self.app.lock:
            self.assertTrue(self.app.disk_paused)
            self.assertEqual(self.app.queue[0]["status"], "waiting")

    # 4. Mid-download disk backpressure preserves .part, doesn't burn tries, pauses item
    def test_mid_download_low_disk_pauses_task_preserves_part_and_does_not_burn_tries(self) -> None:
        user_dir = self.downloads_dir / "bigacct"
        user_dir.mkdir(parents=True, exist_ok=True)
        part_file = user_dir / "video_123.mp4.part"
        part_file.write_bytes(b"partial-video-bytes")

        with self.app.lock:
            self.app.running = True
            self.app.queue = [{
                "id": 10,
                "user": "bigacct",
                "status": "active",
                "round": 68,
                "tries": 1,
            }]
            settings = dict(self.app.settings)

        class FakeProc:
            def __init__(self):
                self.pid = 424242
                self.terminated = False
                self._lines = iter([
                    f"{user_dir / 'ok1.jpg'}\n",
                    f"{user_dir / 'ok2.jpg'}\n",
                ])

            @property
            def stdout(self):
                return self

            def __iter__(self):
                return self._lines

            def poll(self):
                return 0 if self.terminated else None

            def terminate(self):
                self.terminated = True

            def wait(self, timeout=None):
                return -15

            def kill(self):
                self.terminated = True

        fake_proc = FakeProc()
        usage_seq = [
            self._disk_usage_tuple(40, 10.0),
            self._disk_usage_tuple(40, 1.5),
            self._disk_usage_tuple(40, 1.5),
            self._disk_usage_tuple(40, 1.5),
        ]

        with (
            mock.patch.object(self.app, "_resolve_gallery_env", return_value=(str(self.cookies_file), None, None)),
            mock.patch("subprocess.Popen", return_value=fake_proc),
            mock.patch("shutil.disk_usage", side_effect=lambda *_a, **_kw: usage_seq.pop(0) if len(usage_seq) > 1 else usage_seq[0]),
            mock.patch.object(self.app, "_trigger_disk_pressure_sync_locked") as trig_mock,
            mock.patch("xdl_gui.DISK_MONITOR_INTERVAL_SEC", 0.0),
        ):
            self.app._run_item_safe(10, "bigacct", [], settings)

        self.assertTrue(fake_proc.terminated)
        self.assertTrue(part_file.exists(), ".part file must be preserved on disk_full pause")
        trig_mock.assert_called()
        with self.app.lock:
            self.assertTrue(self.app.disk_paused)
            item = self.app.queue[0]
            self.assertEqual(item["status"], "paused_disk_full")
            self.assertEqual(item["tries"], 1, "disk pause must not consume tries")
            self.assertTrue(item.get("resumeFullScan"))
            self.assertEqual(self.app.failures, [])

    # 5. Auto-recovery after cloud sync frees space
    def test_auto_recovery_when_space_freed_checks_sqlite_and_requeues_paused_items(self) -> None:
        with self.app.lock:
            self.app.running = True
            self.app.disk_paused = True
            self.app.disk_pause_reason = "磁盘空间不足"
            self.app.queue = [
                {"id": 10, "user": "bigacct", "status": "paused_disk_full", "round": 68, "tries": 0, "resumeFullScan": True}
            ]

        # Still low (4.1G <= 4G + 256MiB hysteresis) -> _check_disk_backpressure returns True (still paused)
        with mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 4.1)):
            still_paused = self.app._check_disk_backpressure(force=True)
        self.assertTrue(still_paused)
        self.assertTrue(self.app.disk_paused)

        # Space recovered (10G >> 4G + 256MiB) -> runs check_sqlite_health, clears pause (returns False), restores items
        with (
            mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 10.0)),
            mock.patch.object(xdl, "check_sqlite_health", return_value={"ok": True, "databases": []}) as health_mock,
        ):
            still_paused_after = self.app._check_disk_backpressure(force=True)

        self.assertFalse(still_paused_after)
        health_mock.assert_called_once()
        with self.app.lock:
            self.assertFalse(self.app.disk_paused)
            self.assertEqual(self.app.queue[0]["status"], "waiting")
            self.assertTrue(self.app.running)

    # 6. Live stage-sync skips .part/.tmp/active/unverified files and cleans up only verified uploads
    def test_stage_sync_skips_part_tmp_and_deletes_only_after_drive_confirmation(self) -> None:
        self._write_rclone_conf()
        user_dir = self.downloads_dir / "activeuser"
        user_dir.mkdir(parents=True, exist_ok=True)
        old_ts = time.time() - 120

        done_name = "activeuser_2026-01-01_1900000000000000001_01.jpg"
        done_jpg = user_dir / done_name
        done_jpg.write_bytes(b"jpg-bytes-123")
        os.utime(done_jpg, (old_ts, old_ts))

        paired_mp4 = user_dir / "activeuser_2026-01-01_1900000000000000002_01.mp4"
        paired_mp4.write_bytes(b"incomplete-mp4")
        os.utime(paired_mp4, (old_ts, old_ts))
        paired_part = user_dir / "activeuser_2026-01-01_1900000000000000002_01.mp4.part"
        paired_part.write_bytes(b"part-bytes")
        os.utime(paired_part, (old_ts, old_ts))

        tmp_file = user_dir / "activeuser_2026-01-01_1900000000000000003_01.mp4.tmp"
        tmp_file.write_bytes(b"tmp-bytes")
        os.utime(tmp_file, (old_ts, old_ts))

        fresh_jpg = user_dir / "activeuser_2026-01-01_1900000000000000004_01.jpg"
        fresh_jpg.write_bytes(b"freshly-writing")

        stageable = self.app.collect_stageable_files(self.downloads_dir, flat=False, min_age_sec=10.0)
        rel_paths = [s["relRoot"] for s in stageable]
        self.assertEqual(rel_paths, [f"activeuser/{done_name}"])

        class FakeRcloneProc:
            def __init__(self, args, **_kw):
                self.args = args
                self.returncode = 0
                self.stdout = iter([])

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        captured_cmds = []

        def fake_popen(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            return FakeRcloneProc(cmd, **kwargs)

        # Case A: Reconcile does NOT confirm upload -> local done_jpg MUST remain!
        with (
            mock.patch("shutil.which", side_effect=lambda name: "rclone" if name == "rclone" else None),
            mock.patch.object(self.app, "probe_rclone", return_value={"installed": True, "configured": True, "remotes": ["gdrive"]}),
            mock.patch("subprocess.Popen", side_effect=fake_popen),
            mock.patch.object(self.app, "_reconcile_cloud_index", return_value=([], 0)),
        ):
            res_unverified = self.app.stage_sync_completed_files(trigger="test", min_age_sec=10.0)

        self.assertEqual(res_unverified.get("deleted"), 0)
        self.assertTrue(done_jpg.exists(), "Local file must NOT be deleted without Drive verification")
        rclone_cmds = [c for c in captured_cmds if c and c[0] == "rclone"]
        self.assertTrue(rclone_cmds and rclone_cmds[0][1] == "copy", "Stage sync must use rclone copy, never move")
        self.assertNotIn("--delete-empty-src-dirs", rclone_cmds[0])

        # Case B: Reconcile confirms done_jpg -> registered in SQLite & local done_jpg deleted; .part/.tmp untouched
        verified_entry = {
            "username": "activeuser",
            "filename": done_name,
            "size": done_jpg.stat().st_size,
            "cloudFileId": "drv_file_001",
            "cloudUrl": "https://drive.google.com/file/d/drv_file_001/view",
        }

        def fake_reconcile(*_args, **_kwargs):
            updated = xdl.mark_media_cloud_synced([verified_entry])
            return [verified_entry], updated

        with (
            mock.patch("shutil.which", side_effect=lambda name: "rclone" if name == "rclone" else None),
            mock.patch.object(self.app, "probe_rclone", return_value={"installed": True, "configured": True, "remotes": ["gdrive"]}),
            mock.patch("subprocess.Popen", side_effect=fake_popen),
            mock.patch.object(self.app, "_reconcile_cloud_index", side_effect=fake_reconcile),
            mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 20.0)),
        ):
            res_verified = self.app.stage_sync_completed_files(trigger="test", min_age_sec=10.0)

        self.assertEqual(res_verified.get("deleted"), 1)
        self.assertFalse(done_jpg.exists(), "Confirmed uploaded completed file should be deleted when cloudSyncDeleteLocal=True")
        self.assertTrue(paired_mp4.exists())
        self.assertTrue(paired_part.exists())
        self.assertTrue(tmp_file.exists())
        self.assertTrue(fresh_jpg.exists())
        row = xdl.get_media_row("activeuser", done_name)
        self.assertIsNotNone(row)
        self.assertTrue(row["cloudSynced"])
        self.assertTrue(row["localDeleted"])

    def test_stage_sync_respects_cloud_sync_delete_local_false(self) -> None:
        self._write_rclone_conf()
        self.app.update_settings({"cloudSyncDeleteLocal": False})
        user_dir = self.downloads_dir / "keepuser"
        user_dir.mkdir(parents=True, exist_ok=True)
        old_ts = time.time() - 120
        fname = "keepuser_2026-01-01_1900000000000000009_01.jpg"
        jpg = user_dir / fname
        jpg.write_bytes(b"keep-me-locally")
        os.utime(jpg, (old_ts, old_ts))

        class FakeRcloneProc:
            def __init__(self, *_a, **_kw):
                self.returncode = 0
                self.stdout = iter([])

            def poll(self):
                return 0

            def wait(self, timeout=None):
                return 0

        verified_entry = {
            "username": "keepuser",
            "filename": fname,
            "size": jpg.stat().st_size,
            "cloudFileId": "drv_keep_1",
        }
        with (
            mock.patch("shutil.which", side_effect=lambda name: "rclone" if name == "rclone" else None),
            mock.patch.object(self.app, "probe_rclone", return_value={"installed": True, "configured": True, "remotes": ["gdrive"]}),
            mock.patch("subprocess.Popen", return_value=FakeRcloneProc()),
            mock.patch.object(self.app, "_reconcile_cloud_index", return_value=([verified_entry], 1)),
        ):
            res = self.app.stage_sync_completed_files(trigger="test", min_age_sec=10.0)

        self.assertEqual(res.get("deleted"), 0)
        self.assertTrue(jpg.exists(), "cloudSyncDeleteLocal=False must never delete local files")

    # 7. Atomic save() under ENOSPC keeps valid gui_state.json + SQLite health check
    def test_atomic_save_enospc_preserves_existing_state_file_and_checks_sqlite(self) -> None:
        with self.app.lock:
            self.app.round = 68
            self.app.failures = [{
                "id": 1,
                "user": "keep_me",
                "ownerId": 1,
                "round": 68,
                "reason": "disk_full",
                "note": "initial",
                "tries": 0,
                "status": "failed",
            }]
            self.app.save()

        original_text = xdl_gui.STATE_FILE.read_text(encoding="utf-8")
        self.assertIn("keep_me", original_text)

        with (
            mock.patch("os.replace", side_effect=OSError(errno.ENOSPC, "No space left on device")),
            mock.patch.object(self.app, "_trigger_disk_pressure_sync_locked"),
        ):
            with self.app.lock:
                self.app.round = 69
                self.app.save()

        after_text = xdl_gui.STATE_FILE.read_text(encoding="utf-8")
        self.assertEqual(after_text, original_text)
        parsed = json.loads(after_text)
        self.assertEqual(parsed["round"], 68)
        tmp_leftovers = [p for p in self.xdl_home.iterdir() if ".tmp" in p.name]
        self.assertEqual(tmp_leftovers, [])
        self.assertTrue(self.app.disk_paused)

        health = xdl.check_sqlite_health()
        self.assertTrue(health["ok"])

    # 8. Retryability: suspended/notfound never retryable; disk_full retryable once space recovers without burning tries
    def test_retryability_and_manual_retry_behavior(self) -> None:
        with self.app.lock:
            self.app.queue = [
                {"id": 1, "user": "susp_user", "status": "failed", "round": 68, "tries": 1},
                {"id": 2, "user": "gone_user", "status": "failed", "round": 68, "tries": 1},
                {"id": 3, "user": "full_user", "status": "paused_disk_full", "round": 68, "tries": 0},
            ]
            self.app.failures = [
                {"id": 1, "user": "susp_user", "ownerId": 1, "round": 68, "reason": "account_suspended", "note": "User is suspended", "tries": 1, "status": "failed"},
                {"id": 2, "user": "gone_user", "ownerId": 2, "round": 68, "reason": "account_not_found", "note": "Requested user could not be found", "tries": 1, "status": "failed"},
                {"id": 3, "user": "full_user", "ownerId": 3, "round": 68, "reason": "disk_full", "note": "[Errno 28] No space left on device", "tries": 0, "status": "failed"},
            ]

        self.assertFalse(xdl_gui.is_failure_retryable(self.app.failures[0], 3))
        self.assertFalse(xdl_gui.is_failure_retryable(self.app.failures[1], 3))
        self.assertTrue(xdl_gui.is_failure_retryable(self.app.failures[2], 3))

        # Manual retry on suspended / not_found must be rejected
        res_non_retryable = self.app.retry_failures([1, 2])
        self.assertEqual(res_non_retryable.get("queued"), 0)

        # Retry on disk_full while disk is STILL low -> blocked without consuming tries
        with (
            mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 2.0)),
            mock.patch.object(self.app, "_trigger_disk_pressure_sync_locked"),
        ):
            res_low = self.app.retry_failures([3])
        self.assertEqual(res_low.get("queued"), 0)
        self.assertTrue(res_low.get("diskFull"))
        self.assertEqual(self.app.failures[2]["tries"], 0)

        # Clear disk_paused & retry once space recovers -> succeeds, sets item waiting, does not burn tries
        with self.app.lock:
            self.app.disk_paused = False
        with (
            mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 20.0)),
            mock.patch.object(xdl, "check_sqlite_health", return_value={"ok": True, "databases": []}),
        ):
            res_ok = self.app.retry_failures([3])
        self.assertEqual(res_ok.get("queued"), 1)
        self.assertFalse(res_ok.get("diskFull"))
        self.assertEqual(self.app.failures[2]["tries"], 0)
        item3 = next(i for i in self.app.queue if i["id"] == 3)
        self.assertEqual(item3["status"], "waiting")

        # Also reset failure 3 back to failed and test execute_command("--retry") ignores non-retryable suspended/notfound
        with self.app.lock:
            self.app.failures[2]["status"] = "failed"
            item3["status"] = "failed"
        with mock.patch("shutil.disk_usage", return_value=self._disk_usage_tuple(40, 20.0)):
            cmd_res = self.app.execute_command("--retry")
        self.assertTrue(cmd_res.get("ok"))
        self.assertEqual(self.app.failures[0]["status"], "failed")
        self.assertEqual(self.app.failures[1]["status"], "failed")
        self.assertEqual(self.app.failures[2]["status"], "queued")


if __name__ == "__main__":
    unittest.main()
