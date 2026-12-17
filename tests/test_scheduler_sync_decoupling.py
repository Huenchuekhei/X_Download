"""Tests for decoupled background sync, auto-disabling unavailable accounts, probe timeout, and rate-limit backoff."""

from __future__ import annotations

import gc
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import x_downloader as xdl
import xdl_gui
from xdl.cli import main as cli_main
from xdl.config import AppConfig, load_config
from xdl.db import QueueStore
from xdl.errors import DownloadError, ErrorType, classify_download_error
from xdl.probe import probe_account_incremental
from xdl.redact import GLOBAL_REDACTOR
from xdl.scheduler import Scheduler


def _disk_usage(total_mb: float = 40960, free_mb: float = 10240):
    mib = 1024**2
    total = int(total_mb * mib)
    free = int(free_mb * mib)
    return shutil._ntuple_diskusage(total, max(0, total - free), free)


@dataclass
class FakeUploadedRecord:
    filename: str
    file_id: str
    web_view_link: str
    drive_path: str = "X视频归档/alice/2026-12"
    size_bytes: int = 1024
    mime_type: str = "video/mp4"

    def to_db_dict(self) -> dict[str, Any]:
        return {
            "filename": self.filename,
            "file_id": self.file_id,
            "web_view_link": self.web_view_link,
            "drive_path": self.drive_path,
            "size_bytes": self.size_bytes,
            "mime_type": self.mime_type,
        }


@dataclass
class FakeClock:
    now: float = 1_700_000_000.0

    def time(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.now += float(sec)


class FakeAltareDriver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.manifests: list[dict[str, Any]] = []
        self.exec_handler: Callable[[dict[str, Any], Callable[[dict[str, Any]], None], int], int] | None = None

    def wake(self, timeout_sec: int) -> None:
        self.calls.append(f"wake:{timeout_sec}")

    def sleep(self) -> None:
        self.calls.append("sleep")

    def status(self) -> str:
        return "online"

    def ping(self, timeout_sec: int | None = None) -> bool:
        self.calls.append("ping")
        return True

    def exec_batch(
        self,
        manifest: dict[str, Any],
        on_event: Callable[[dict[str, Any]], None],
        timeout_sec: int,
    ) -> int:
        self.calls.append(f"exec_batch:{len(manifest.get('tasks', []))}")
        self.manifests.append(manifest)
        if self.exec_handler is not None:
            return self.exec_handler(manifest, on_event, timeout_sec)
        return 0


class SyncDecouplingTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.cfg = AppConfig(
            node_role="flexus",
            xdl_home=self.base / "xdl_home",
            temp_dir=self.base / "tmp",
            log_dir=self.base / "logs",
            queue_db_path=self.base / "xdl_home" / "queue.sqlite3",
            rclone_config_path=self.base / "xdl_home" / "rclone.conf",
            box_enabled=False,
            altare_enabled=True,
            altare_ssh_host="altare.example.test",
            altare_concurrency=2,
            disk_min_free_mb=1,
            primary_concurrency=1,
            sync_interval_hours=6.0,
        )
        self.store = QueueStore(self.cfg.queue_db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def test_blocking_sync_does_not_block_altare_or_light_dispatch_and_runs_single_flight(self) -> None:
        self.store.upsert_account("prot_u", protected=True, enabled=True)
        self.store.mark_account_backfill_completed("prot_u", True)
        self.store.upsert_account("pub_u", protected=False, enabled=True)
        self.store.mark_account_backfill_completed("pub_u", True)

        self.store.enqueue_tweet_task("pub_u", "1001", is_heavy=True, heavy_reason="4k", estimated_bytes=2048)
        self.store.enqueue_tweet_task("prot_u", "1002", is_heavy=False, estimated_bytes=512)

        altare_drv = FakeAltareDriver()

        def complete_altare(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
            for item in manifest["tasks"]:
                tid = item["tweet_id"]
                on_event(
                    {
                        "type": "tweet_completed",
                        "batch_id": manifest["batch_id"],
                        "task_id": item["task_id"],
                        "tweet_id": tid,
                        "username": item["username"],
                        "drive_primary_url": f"https://drive.google.com/file/d/fid_{tid}/view",
                        "files": [
                            {
                                "filename": f"{tid}.mp4",
                                "file_id": f"fid_{tid}",
                                "web_view_link": f"https://drive.google.com/file/d/fid_{tid}/view",
                                "size_bytes": 2048,
                            }
                        ],
                        "total_bytes": 2048,
                    }
                )
            return 0

        altare_drv.exec_handler = complete_altare

        class MockDownloader:
            def __init__(self, tmp_dir: Path) -> None:
                self.tmp_dir = tmp_dir
                self.calls: list[str] = []

            def download_tweet(self, *, tweet_id: str, **kwargs: Any) -> tuple[list[Path], Path]:
                self.calls.append(tweet_id)
                stage = self.tmp_dir / f"xdl_stage_{tweet_id}"
                stage.mkdir(parents=True, exist_ok=True)
                fpath = stage / f"{tweet_id}.jpg"
                fpath.write_bytes(b"img")
                return [fpath], stage

            @staticmethod
            def cleanup_stage_dir(stage_dir: Path) -> None:
                shutil.rmtree(stage_dir, ignore_errors=True)

        class MockUploader:
            def upload_and_verify(self, local_files: list[Path], *, tweet_id: str, **kwargs: Any) -> list[FakeUploadedRecord]:
                return [
                    FakeUploadedRecord(
                        filename=local_files[0].name,
                        file_id=f"fid_{tweet_id}",
                        web_view_link=f"https://drive.google.com/file/d/fid_{tweet_id}/view",
                    )
                ]

            def sync_legacy_ledger(self, username: str, tweet_id: str, records: list[Any]) -> None:
                pass

        sync_entered = threading.Event()
        release_sync = threading.Event()
        sync_call_count = 0
        sync_count_lock = threading.Lock()

        dl = MockDownloader(self.cfg.temp_dir)
        sched = Scheduler(
            self.cfg,
            store=self.store,
            downloader=dl,
            uploader=MockUploader(),
            altare_driver=altare_drv,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        def fake_blocking_sync(*, now: float | None = None, only_user: str | None = None) -> dict[str, Any]:
            nonlocal sync_call_count
            with sync_count_lock:
                sync_call_count += 1
            sync_entered.set()
            release_sync.wait(timeout=5.0)
            self.store.set_state("next_incremental_sync_at", str(float(now or self.clock.time()) + 21600.0))
            return {
                "skipped": False,
                "accounts_synced": 2,
                "backfills_enqueued": 0,
                "light_enqueued": 0,
                "heavy_enqueued": 0,
                "errors": [],
                "next_incremental_sync_at": float(now or self.clock.time()) + 21600.0,
            }

        sched.run_incremental_sync = fake_blocking_sync  # type: ignore[method-assign]

        try:
            with mock.patch("shutil.disk_usage", return_value=_disk_usage()):
                tick1 = sched.run_tick(now=self.clock.time())
                self.assertTrue(sync_entered.wait(timeout=2.0), "Background sync did not start")
                self.assertTrue(tick1["sync_started"])
                self.assertTrue(sched.is_sync_running())
                self.assertIsNotNone(tick1["altare_result"])
                self.assertEqual(tick1["altare_result"]["completed_tweets"], 1)
                self.assertEqual(tick1["light_dispatched"], 1)
                self.assertTrue(self.store.is_tweet_completed("1001"))
                self.assertTrue(self.store.is_tweet_completed("1002"))

                # Subsequent ticks while sync is still blocked keep advancing heartbeat,
                # dispatching new tasks, and NEVER launch a second concurrent sync.
                self.store.enqueue_tweet_task("pub_u", "1003", is_heavy=True, heavy_reason="4k")
                self.clock.now += 15.0
                tick2 = sched.run_tick(now=self.clock.time())
                self.assertFalse(tick2["sync_started"])
                self.assertTrue(tick2["sync_running"])
                self.assertIsNotNone(tick2["altare_result"])
                self.assertEqual(tick2["altare_result"]["completed_tweets"], 1)
                self.assertTrue(self.store.is_tweet_completed("1003"))
                self.assertEqual(float(self.store.get_state("flexus_last_heartbeat_at") or "0"), self.clock.now)
                self.assertEqual(sync_call_count, 1)
        finally:
            release_sync.set()
            self.assertTrue(sched.wait_for_sync(timeout=3.0))

        # Next tick collects finished sync result cleanly
        self.clock.now += 15.0
        with mock.patch("shutil.disk_usage", return_value=_disk_usage()):
            tick3 = sched.run_tick(now=self.clock.time())
        self.assertIsNotNone(tick3["sync_result"])
        self.assertFalse(tick3["sync_result"]["skipped"])
        self.assertFalse(tick3["sync_running"])

    def test_blocking_real_probe_allows_dispatch_and_recovers_stale_state_on_restart(self) -> None:
        self.store.upsert_account("alice", enabled=True)
        self.store.mark_account_backfill_completed("alice", True)
        self.store.enqueue_tweet_task("alice", "2001", is_heavy=False)

        probe_started = threading.Event()
        release_probe = threading.Event()
        probe_calls: list[str] = []

        def slow_probe(username: str, cfg: AppConfig, **kwargs: Any) -> list[Any]:
            probe_calls.append(username)
            probe_started.set()
            release_probe.wait(timeout=5.0)
            return []

        dl = mock.MagicMock()
        stage = self.cfg.temp_dir / "xdl_stage_2001"
        stage.mkdir(parents=True, exist_ok=True)
        f = stage / "2001.jpg"
        f.write_bytes(b"ok")
        dl.download_tweet.return_value = ([f], stage)

        ul = mock.MagicMock()
        ul.upload_and_verify.return_value = [
            FakeUploadedRecord(
                filename="2001.jpg",
                file_id="fid_2001",
                web_view_link="https://drive.google.com/file/d/fid_2001/view",
            )
        ]

        sched = Scheduler(
            self.cfg,
            store=self.store,
            downloader=dl,
            uploader=ul,
            probe_fn=slow_probe,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )
        try:
            with mock.patch("shutil.disk_usage", return_value=_disk_usage()):
                tick = sched.run_tick(now=self.clock.time())
                self.assertTrue(probe_started.wait(timeout=2.0))
                self.assertTrue(tick["sync_started"])
                self.assertEqual(tick["light_dispatched"], 1)
                self.assertTrue(self.store.is_tweet_completed("2001"))
                self.assertEqual(self.store.get_state("sync_in_progress"), "true")
        finally:
            release_probe.set()
            self.assertTrue(sched.wait_for_sync(timeout=3.0))

        self.assertEqual(self.store.get_state("sync_in_progress"), "false")
        self.assertEqual(probe_calls, ["alice"])

        # Simulate process restart after crash with stale sync_in_progress="true" and a disabled account
        self.store.set_state("sync_in_progress", "true")
        self.store.set_account_enabled("alice", False, reason="auto_disabled (not_found_404): User is suspended")
        cfg_watch = AppConfig(
            node_role="flexus",
            xdl_home=self.cfg.xdl_home,
            temp_dir=self.cfg.temp_dir,
            log_dir=self.cfg.log_dir,
            queue_db_path=self.cfg.queue_db_path,
            box_enabled=False,
            altare_enabled=False,
            watch_accounts=["alice", "brand_new_user"],
        )
        restarted = Scheduler(cfg_watch, store=self.store, time_fn=self.clock.time, sleep_fn=self.clock.sleep)
        restarted.startup_recover()
        self.assertEqual(self.store.get_state("sync_in_progress"), "false")
        alice_row = self.store.get_account("alice")
        new_row = self.store.get_account("brand_new_user")
        assert alice_row is not None and new_row is not None
        self.assertEqual(alice_row["enabled"], 0)
        self.assertEqual(new_row["enabled"], 1)


class AccountAutoDisableAndReenableTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.xdl_home = self.base / "xdl_home"
        self.xdl_home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.xdl_home / "queue.sqlite3"
        self.cfg = AppConfig(
            node_role="flexus",
            xdl_home=self.xdl_home,
            temp_dir=self.base / "tmp",
            log_dir=self.base / "logs",
            queue_db_path=self.db_path,
            box_enabled=False,
            altare_enabled=False,
            protected_accounts={"shishi77466"},
            account_disable_threshold=3,
        )
        self.store = QueueStore(self.db_path)
        self.clock = FakeClock()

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

    def tearDown(self) -> None:
        self.store.close()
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

    def test_auto_disable_threshold_protected_exemption_timeout_exclusion_and_reenable(self) -> None:
        for uname, prot in (
            ("susp_u", False),
            ("missing_u", False),
            ("timeout_u", False),
            ("shishi77466", True),
        ):
            self.store.upsert_account(uname, protected=prot, enabled=True)
            self.store.mark_account_backfill_completed(uname, True)

        probed_history: list[str] = []

        def fake_probe(username: str, cfg: AppConfig, **kwargs: Any) -> list[Any]:
            probed_history.append(username)
            if username == "susp_u":
                raise DownloadError(ErrorType.NOT_FOUND_404, "NotFoundError: User is suspended")
            if username == "missing_u":
                raise DownloadError(
                    ErrorType.NOT_FOUND_404,
                    "NotFoundError: Requested user could not be found",
                )
            if username == "shishi77466":
                raise DownloadError(
                    ErrorType.NOT_FOUND_404,
                    "NotFoundError: Requested user could not be found",
                )
            if username == "timeout_u":
                raise DownloadError(ErrorType.NETWORK_TIMEOUT, "gallery-dl probe timed out after 60s")
            return []

        sched = Scheduler(
            self.cfg,
            store=self.store,
            probe_fn=fake_probe,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        # Round 1 & 2: failing accounts stay enabled (streak 1 -> 2)
        for expected_streak in (1, 2):
            self.clock.now += 100.0
            res = sched.run_incremental_sync(now=self.clock.time())
            self.assertEqual(res["auto_disabled_accounts"], [])
            self.assertEqual(res["timed_out_accounts"], ["timeout_u"])
            for u in ("susp_u", "missing_u"):
                acct = self.store.get_account(u)
                assert acct is not None
                self.assertEqual(acct["enabled"], 1)
                self.assertEqual(acct["consecutive_probe_failures"], expected_streak)

        # Round 3: reaches threshold=3 -> susp_u and missing_u are auto-disabled & logged;
        # timeout_u and PROTECTED_ACCOUNTS (shishi77466) remain enabled with streak 0.
        self.clock.now += 100.0
        with self.assertLogs("xdl.scheduler", level="WARNING") as logs:
            res3 = sched.run_incremental_sync(now=self.clock.time())

        self.assertEqual(set(res3["auto_disabled_accounts"]), {"susp_u", "missing_u"})
        self.assertTrue(any("Auto-disabled account @susp_u" in msg for msg in logs.output))
        self.assertTrue(any("Auto-disabled account @missing_u" in msg for msg in logs.output))

        for u in ("susp_u", "missing_u"):
            acct = self.store.get_account(u)
            assert acct is not None
            self.assertEqual(acct["enabled"], 0)
            self.assertEqual(acct["consecutive_probe_failures"], 3)
            self.assertIn("auto_disabled", acct["disabled_reason"])

        timeout_acct = self.store.get_account("timeout_u")
        prot_acct = self.store.get_account("shishi77466")
        assert timeout_acct is not None and prot_acct is not None
        self.assertEqual(timeout_acct["enabled"], 1)
        self.assertEqual(timeout_acct["consecutive_probe_failures"], 0)
        self.assertEqual(prot_acct["enabled"], 1)
        self.assertEqual(prot_acct["consecutive_probe_failures"], 0)

        # Round 4 & 5: disabled accounts are skipped; shishi77466 & timeout_u still enabled after 5 rounds
        probed_history.clear()
        for _ in range(2):
            self.clock.now += 100.0
            sched.run_incremental_sync(now=self.clock.time())

        self.assertNotIn("susp_u", probed_history)
        self.assertNotIn("missing_u", probed_history)
        self.assertEqual(probed_history.count("shishi77466"), 2)
        self.assertEqual(probed_history.count("timeout_u"), 2)
        self.assertEqual(self.store.get_account("shishi77466")["enabled"], 1)  # type: ignore[index]
        self.assertEqual(self.store.get_account("timeout_u")["enabled"], 1)  # type: ignore[index]

        # CLI `account list --disabled-only`, `status`, and `account enable`
        def run_cli(*argv: str) -> tuple[int, Any]:
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["--json", *argv], cfg=self.cfg, scheduler=sched)
            return rc, json.loads(buf.getvalue())

        rc, disabled_out = run_cli("account", "list", "--disabled-only")
        self.assertEqual(rc, 0)
        self.assertEqual({a["username"] for a in disabled_out["accounts"]}, {"susp_u", "missing_u"})

        rc, status_out = run_cli("status")
        self.assertEqual(rc, 0)
        self.assertEqual(status_out["queue"]["disabled_accounts"], 2)
        self.assertEqual({a["username"] for a in status_out["disabled_accounts"]}, {"susp_u", "missing_u"})

        rc, enable_out = run_cli("account", "enable", "@susp_u")
        self.assertEqual(rc, 0)
        self.assertEqual(enable_out["enabled"], 1)
        self.assertEqual(enable_out["consecutive_probe_failures"], 0)
        self.assertEqual(enable_out["disabled_reason"], "")

        # Web UI /api/nodes exposes disabledAccounts and POST /api/accounts/enable restores missing_u
        env_patch = {
            "XDL_HOME": str(self.xdl_home),
            "XDL_QUEUE_DB_PATH": str(self.db_path),
            "XDL_ALTARE_ENABLED": "false",
        }
        with mock.patch.dict(os.environ, env_patch):
            app = xdl_gui.AppState(
                state_file=xdl_gui.STATE_FILE,
                cloud_mode=False,
                require_auth=False,
                start_background=False,
            )
            server = xdl_gui.serve(app, host="127.0.0.1", port=0)
            try:
                base_url = f"http://127.0.0.1:{server.server_address[1]}"
                with urllib.request.urlopen(f"{base_url}/api/nodes", timeout=5) as resp:
                    nodes_body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(nodes_body["disabledAccountsCount"], 1)
                self.assertEqual(nodes_body["disabledAccounts"][0]["username"], "missing_u")

                req = urllib.request.Request(
                    f"{base_url}/api/accounts/enable",
                    data=json.dumps({"username": "@missing_u"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    re_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(re_body["ok"])
                self.assertEqual(re_body["account"]["enabled"], 1)
                self.assertEqual(re_body["state"]["workerNodes"]["disabledAccountsCount"], 0)
            finally:
                server.shutdown()
                server.server_close()
                app.stop.set()

    def test_successful_sync_resets_consecutive_failure_streak(self) -> None:
        self.store.upsert_account("flaky_u", enabled=True)
        self.store.mark_account_backfill_completed("flaky_u", True)

        should_fail = {"flag": True}

        def fake_probe(username: str, cfg: AppConfig, **kwargs: Any) -> list[Any]:
            if should_fail["flag"]:
                raise DownloadError(ErrorType.NOT_FOUND_404, "User 'flaky_u' is suspended")
            return []

        sched = Scheduler(
            self.cfg,
            store=self.store,
            probe_fn=fake_probe,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        # 2 failures -> streak 2
        sched.run_incremental_sync(now=self.clock.time())
        self.clock.now += 10.0
        sched.run_incremental_sync(now=self.clock.time())
        self.assertEqual(self.store.get_account("flaky_u")["consecutive_probe_failures"], 2)  # type: ignore[index]

        # 1 success -> streak resets to 0
        should_fail["flag"] = False
        self.clock.now += 10.0
        sched.run_incremental_sync(now=self.clock.time())
        self.assertEqual(self.store.get_account("flaky_u")["consecutive_probe_failures"], 0)  # type: ignore[index]

        # 2 more failures -> streak 2, still enabled (< 3)
        should_fail["flag"] = True
        self.clock.now += 10.0
        sched.run_incremental_sync(now=self.clock.time())
        self.clock.now += 10.0
        sched.run_incremental_sync(now=self.clock.time())
        acct = self.store.get_account("flaky_u")
        assert acct is not None
        self.assertEqual(acct["enabled"], 1)
        self.assertEqual(acct["consecutive_probe_failures"], 2)


class ProbeTimeoutAndRateLimitTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def test_probe_timeout_and_disable_threshold_env_vars(self) -> None:
        empty_env = self.base / "missing.env"
        default_cfg = load_config(env_path=empty_env, environ={})
        self.assertEqual(default_cfg.probe_timeout_sec, 60)
        self.assertEqual(default_cfg.account_disable_threshold, 3)

        custom_cfg = load_config(
            env_path=empty_env,
            environ={
                "XDL_HOME": str(self.base / "xdl_home"),
                "XDL_TEMP_DIR": str(self.base / "tmp"),
                "XDL_PROBE_TIMEOUT_SEC": "42",
                "XDL_ACCOUNT_DISABLE_THRESHOLD": "5",
            },
        )
        self.assertEqual(custom_cfg.probe_timeout_sec, 42)
        self.assertEqual(custom_cfg.account_disable_threshold, 5)

        seen_timeouts: list[int | None] = []
        seen_ratelimit_opts: list[Any] = []

        def fake_runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            seen_timeouts.append(kwargs.get("timeout"))
            cfg_path = Path(cmd[cmd.index("--config") + 1])
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
            seen_ratelimit_opts.append(parsed["extractor"]["twitter"].get("ratelimit"))
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")

        probe_account_incremental(
            "alice",
            custom_cfg,
            completed_tweet_ids=set(),
            runner=fake_runner,
        )
        self.assertEqual(seen_timeouts, [42])
        self.assertEqual(seen_ratelimit_opts, ["abort"])

    def test_rate_limit_waiting_message_classification_and_early_sync_stop(self) -> None:
        waiting_msg = "[twitter][info] Waiting for 33 seconds until 14:25:00 (rate limit)"
        err_type, _, retry_after = classify_download_error(waiting_msg)
        self.assertEqual(err_type, ErrorType.RATE_LIMIT_429)
        self.assertEqual(retry_after, 33)

        susp_type, _, _ = classify_download_error("[twitter][error] User 'dead_user' is suspended")
        self.assertEqual(susp_type, ErrorType.NOT_FOUND_404)

        cfg = AppConfig(
            node_role="flexus",
            xdl_home=self.base / "xdl_home",
            temp_dir=self.base / "tmp",
            log_dir=self.base / "logs",
            queue_db_path=self.base / "xdl_home" / "queue.sqlite3",
            probe_timeout_sec=15,
            rate_limit_cooldown_sec=180,
            account_disable_threshold=3,
        )

        # Even if gallery-dl exited 0 with empty stdout and printed rate-limit wait on stderr,
        # probe_account_incremental raises RATE_LIMIT_429 immediately.
        def rl_runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(returncode=0, stdout="", stderr=waiting_msg)

        with self.assertRaises(DownloadError) as ctx_rl:
            probe_account_incremental(
                "user_b",
                cfg,
                completed_tweet_ids=set(),
                runner=rl_runner,
            )
        self.assertEqual(ctx_rl.exception.error_type, ErrorType.RATE_LIMIT_429)
        self.assertEqual(ctx_rl.exception.retry_after_sec, 33)

        # TimeoutExpired with rate-limit stderr also maps to RATE_LIMIT_429
        def rl_timeout_runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
            raise subprocess.TimeoutExpired(
                cmd=cmd,
                timeout=15,
                output=b"",
                stderr=waiting_msg.encode("utf-8"),
            )

        with self.assertRaises(DownloadError) as ctx_rl_to:
            probe_account_incremental(
                "user_b",
                cfg,
                completed_tweet_ids=set(),
                runner=rl_timeout_runner,
            )
        self.assertEqual(ctx_rl_to.exception.error_type, ErrorType.RATE_LIMIT_429)
        self.assertEqual(ctx_rl_to.exception.retry_after_sec, 33)

        # During run_incremental_sync, rate limit on user_b stops the round early without crashing
        # or probing user_c / user_d, and never disables user_b.
        store = QueueStore(cfg.queue_db_path)
        clock = FakeClock()
        try:
            for uname in ("user_a", "user_b", "user_c", "user_d"):
                store.upsert_account(uname, enabled=True)
                store.mark_account_backfill_completed(uname, True)

            probed_order: list[str] = []

            def sync_probe(username: str, cfg_arg: AppConfig, **kwargs: Any) -> list[Any]:
                probed_order.append(username)
                if username == "user_b":
                    return probe_account_incremental(
                        username,
                        cfg_arg,
                        completed_tweet_ids=set(),
                        runner=rl_runner,
                    )
                return []

            sched = Scheduler(
                cfg,
                store=store,
                probe_fn=sync_probe,
                time_fn=clock.time,
                sleep_fn=clock.sleep,
            )
            res = sched.run_incremental_sync(now=clock.time())
            self.assertFalse(res["skipped"])
            self.assertTrue(res["rate_limited"])
            self.assertEqual(res["rate_limited_skipped"], 2)
            self.assertEqual(probed_order, ["user_a", "user_b"])
            cd_until = float(store.get_state("x_cooldown_until") or "0")
            self.assertGreaterEqual(cd_until, clock.time() + cfg.rate_limit_cooldown_sec)

            acct_b = store.get_account("user_b")
            assert acct_b is not None
            self.assertEqual(acct_b["enabled"], 1)
            self.assertEqual(acct_b["consecutive_probe_failures"], 0)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
