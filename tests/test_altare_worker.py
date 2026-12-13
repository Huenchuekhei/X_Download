"""Comprehensive unit tests for Altare remote worker, leases, stickiness, backpressure, and GUI."""

from __future__ import annotations

import base64
import errno
import gc
import io
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from unittest import mock

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import x_downloader as xdl
import xdl_gui
from xdl.box_controller import AltareDriver, BoxController, RemoteWorkerDriver, create_altare_driver
from xdl.cli import main as cli_main
from xdl.config import AppConfig, load_config, materialize_cookies_file
from xdl.db import QueueStore, TaskStatus, compute_sticky_node
from xdl.errors import (
    DriveUploadError,
    ErrorType,
    classify_download_error,
    classify_drive_error,
    is_disk_full_error,
)
from xdl.proxy_router import ProxyRouter
from xdl.redact import GLOBAL_REDACTOR, redact_text
from xdl.scheduler import Scheduler
from xdl.worker import _classify_exception, run_manifest


GIB = 1024**3
MIB = 1024**2


def _disk_usage(total_mb: float, free_mb: float):
    total = int(total_mb * MIB)
    free = int(free_mb * MIB)
    used = max(0, total - free)
    return shutil._ntuple_diskusage(total, used, free)


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = float(initial)
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.sleeps.append(float(sec))
        self.now += float(sec)


@dataclass
class FakeUploadedRecord:
    filename: str
    file_id: str
    web_view_link: str
    drive_path: str = "X视频归档/alice/2026-12"
    size_bytes: int = 2048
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


class _CaptureStdin(io.StringIO):
    def __init__(self, sink: list[str]) -> None:
        super().__init__()
        self._sink = sink

    def close(self) -> None:
        self._sink.append(self.getvalue())
        super().close()


class FakeBoxDriver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.ping_result: bool = True
        self.status_value: str = "sleeping"
        self.exec_handler: Callable[[dict[str, Any], Callable[[dict[str, Any]], None], int], int] | None = None

    def wake(self, timeout_sec: int) -> None:
        self.calls.append(f"wake:{timeout_sec}")
        self.status_value = "running"

    def sleep(self) -> None:
        self.calls.append("sleep")
        self.status_value = "sleeping"

    def status(self) -> str:
        self.calls.append("status")
        return self.status_value

    def ping(self) -> bool:
        self.calls.append("ping")
        return self.ping_result

    def exec_batch(
        self,
        manifest: dict[str, Any],
        on_event: Callable[[dict[str, Any]], None],
        timeout_sec: int,
    ) -> int:
        self.calls.append(f"exec_batch:{len(manifest.get('tasks', []))}")
        if self.exec_handler is not None:
            return self.exec_handler(manifest, on_event, timeout_sec)
        return 0


class FakeAltareDriver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.ping_result: bool = True
        self.manifests: list[dict[str, Any]] = []
        self.exec_handler: Callable[[dict[str, Any], Callable[[dict[str, Any]], None], int], int] | None = None

    def wake(self, timeout_sec: int) -> None:
        self.calls.append(f"wake:{timeout_sec}")

    def sleep(self) -> None:
        self.calls.append("sleep")

    def status(self) -> str:
        self.calls.append("status")
        return "online" if self.ping_result else "offline"

    def ping(self, timeout_sec: int | None = None) -> bool:
        self.calls.append("ping")
        return self.ping_result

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


def _make_cfg(base: Path, **overrides: Any) -> AppConfig:
    defaults: dict[str, Any] = {
        "node_role": "flexus",
        "xdl_home": base / "xdl_home",
        "temp_dir": base / "tmp",
        "log_dir": base / "logs",
        "queue_db_path": base / "xdl_home" / "queue.sqlite3",
        "rclone_config_path": base / "xdl_home" / "rclone.conf",
        "disk_min_free_mb": 2048,
        "box_enabled": False,
        "altare_enabled": True,
        "altare_ssh_host": "altare.example.test",
        "altare_ssh_port": 25428,
        "altare_ssh_user": "deploy",
        "altare_ssh_key_path": str(base / "keys" / "altare_ed25519"),
        "altare_remote_repo_dir": "/opt/altare/X_Download",
        "altare_concurrency": 2,
        "altare_batch_max_bytes": 6 * GIB,
        "altare_lease_sec": 900,
        "altare_light_overflow_threshold": 20,
        "altare_batch_max_tasks": 30,
        "altare_batch_timeout_sec": 3600,
        "hk_proxy_enabled": True,
        "hk_proxy_host": "183.87.153.212",
        "hk_proxy_port": 10808,
        "hk_proxy_local_direct": True,
        "sync_interval_hours": 6.0,
    }
    defaults.update(overrides)
    return AppConfig(**defaults)


class AltareDriverAndDispatchTests(unittest.TestCase):
    """Scenario 1 & 9: Mock SSH AltareDriver mechanics, full dispatch flow, and feature flag OFF."""

    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.cfg = _make_cfg(self.base)
        self.store = QueueStore(self.cfg.queue_db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def test_altare_driver_wake_sleep_ping_status_and_custom_ssh_cmd(self) -> None:
        drv = create_altare_driver(self.cfg)
        self.assertIsInstance(drv, AltareDriver)
        self.assertIsInstance(drv, RemoteWorkerDriver)

        with mock.patch("subprocess.run") as run_mock, mock.patch("subprocess.Popen") as popen_mock:
            self.assertIsNone(drv.wake(120))
            self.assertIsNone(drv.sleep())
            run_mock.assert_not_called()
            popen_mock.assert_not_called()

        seen_run_cmds: list[list[str]] = []
        seen_timeouts: list[int] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            seen_run_cmds.append(cmd)
            seen_timeouts.append(kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        with mock.patch("subprocess.run", side_effect=fake_run):
            self.assertTrue(drv.ping(timeout_sec=7))
            self.assertEqual(drv.status(), "online")

        self.assertEqual(seen_timeouts, [7, 15])
        ping_cmd = seen_run_cmds[0]
        self.assertEqual(ping_cmd[0], "ssh")
        self.assertIn("-p", ping_cmd)
        self.assertEqual(ping_cmd[ping_cmd.index("-p") + 1], "25428")
        self.assertIn("-i", ping_cmd)
        self.assertEqual(ping_cmd[ping_cmd.index("-i") + 1], self.cfg.altare_ssh_key_path)
        self.assertIn("deploy@altare.example.test", ping_cmd)
        self.assertEqual(ping_cmd[-1], "true")

        # Timeout or missing host reports offline/False cleanly
        with mock.patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=ping_cmd, timeout=5),
        ):
            self.assertFalse(drv.ping(timeout_sec=5))
            self.assertEqual(drv.status(), "offline")

        no_host_cfg = _make_cfg(self.base, altare_ssh_host="")
        self.assertFalse(AltareDriver(no_host_cfg).ping())

        # exec_batch verifies SSH command & stdin/NDJSON streaming
        popen_cmds: list[list[str]] = []
        stdin_captures: list[str] = []

        class FakeProc:
            def __init__(self, cmd: list[str], **kwargs: Any) -> None:
                popen_cmds.append(cmd)
                self.stdin = _CaptureStdin(stdin_captures)
                self.stdout = io.StringIO(
                    '{"type":"heartbeat","batch_id":"b_cmd","ts":1700000001}\n'
                    '{"type":"tweet_completed","batch_id":"b_cmd","task_id":1,"tweet_id":"t1"}\n'
                )
                self.stderr = io.StringIO("")
                self.returncode = 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def kill(self) -> None:
                pass

        events: list[dict[str, Any]] = []
        with mock.patch("subprocess.Popen", FakeProc):
            rc = drv.exec_batch({"batch_id": "b_cmd", "tasks": [{"task_id": 1}]}, events.append, timeout_sec=60)

        self.assertEqual(rc, 0)
        self.assertEqual([e["type"] for e in events], ["heartbeat", "tweet_completed"])
        self.assertIn("-p", popen_cmds[0])
        self.assertIn("25428", popen_cmds[0])
        self.assertIn("-i", popen_cmds[0])
        self.assertIn(self.cfg.altare_ssh_key_path, popen_cmds[0])
        self.assertIn("/opt/altare/X_Download/deploy/altare/run_batch.sh", popen_cmds[0][-1])
        sent_manifest = json.loads(stdin_captures[0])
        self.assertEqual(sent_manifest["batch_id"], "b_cmd")

    def test_altare_full_dispatch_flow_pending_heavy_to_completed(self) -> None:
        tid = self.store.enqueue_tweet_task(
            "alice",
            "90001",
            tweet_url="https://x.com/alice/status/90001",
            tweet_created_at="2026-12-10T10:00:00Z",
            is_heavy=True,
            heavy_reason="4k",
            estimated_bytes=120 * MIB,
        )
        assert tid is not None
        self.store.set_state("next_incremental_sync_at", str(self.clock.time() + 3600))

        downloader = mock.MagicMock()
        uploader = mock.MagicMock()
        driver = create_altare_driver(self.cfg)
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            downloader=downloader,
            uploader=uploader,
            altare_driver=driver,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        stdin_captures: list[str] = []

        class FakeSshPopen:
            def __init__(self, cmd: list[str], **kwargs: Any) -> None:
                self.stdin = _CaptureStdin(stdin_captures)
                payload = [
                    {"type": "heartbeat", "batch_id": "live", "node": "altare", "ts": self.now_ts()},
                    {
                        "type": "tweet_completed",
                        "task_id": tid,
                        "tweet_id": "90001",
                        "username": "alice",
                        "tweet_url": "https://x.com/alice/status/90001",
                        "tweet_created_at": "2026-12-10T10:00:00Z",
                        "drive_primary_url": "https://drive.google.com/file/d/fid_90001/view",
                        "files": [
                            {
                                "filename": "alice_2026-12-10_90001_01.mp4",
                                "file_id": "fid_90001",
                                "web_view_link": "https://drive.google.com/file/d/fid_90001/view",
                                "size_bytes": 125_000_000,
                            }
                        ],
                        "total_bytes": 125_000_000,
                    },
                ]
                self.stdout = io.StringIO("\n".join(json.dumps(x) for x in payload) + "\n")
                self.stderr = io.StringIO("")
                self.returncode = 0

            def now_ts(self) -> float:
                return 1_700_000_005.0

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def kill(self) -> None:
                pass

        with (
            mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)),
            mock.patch("subprocess.run", return_value=subprocess.CompletedProcess(["ssh"], 0)),
            mock.patch("subprocess.Popen", FakeSshPopen),
        ):
            res = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time())

        assert res is not None
        self.assertTrue(res["ok"])
        self.assertEqual(res["dispatched"], 1)
        self.assertEqual(res["completed_tweets"], 1)

        # Verify task & completed_tweets & zero local Flexus downloads
        row = self.store._conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        assert row is not None
        self.assertEqual(row["status"], TaskStatus.COMPLETED.value)
        self.assertEqual(row["assigned_node"], "altare")
        self.assertTrue(self.store.is_tweet_completed("90001"))

        comp_row = self.store._conn.execute(
            "SELECT * FROM completed_tweets WHERE tweet_id = ?", ("90001",)
        ).fetchone()
        assert comp_row is not None
        self.assertEqual(comp_row["completed_by"], "altare")
        self.assertEqual(comp_row["drive_primary_url"], "https://drive.google.com/file/d/fid_90001/view")

        downloader.download_tweet.assert_not_called()
        uploader.sync_legacy_ledger.assert_called_once()
        temp_entries = list(self.cfg.temp_dir.iterdir()) if self.cfg.temp_dir.exists() else []
        self.assertEqual(temp_entries, [])

        sent = json.loads(stdin_captures[0])
        self.assertEqual(sent["tasks"][0]["use_proxy"], False)

    def test_feature_flag_off_never_pings_or_dispatches_altare(self) -> None:
        real_now = time.time()
        self.clock.now = real_now
        cfg_off = _make_cfg(self.base, altare_enabled=False, box_enabled=True)
        light_id = self.store.enqueue_tweet_task("alice", "101", is_heavy=False)
        heavy_id = self.store.enqueue_tweet_task("alice", "102", is_heavy=True, heavy_reason="4k")
        assert light_id is not None and heavy_id is not None
        self.store.set_state("next_incremental_sync_at", str(real_now + 3600))

        altare_drv = FakeAltareDriver()
        box_drv = FakeBoxDriver()

        def box_exec(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
            for item in manifest["tasks"]:
                on_event(
                    {
                        "type": "tweet_completed",
                        "task_id": item["task_id"],
                        "tweet_id": item["tweet_id"],
                        "username": item["username"],
                        "drive_primary_url": f"https://drive.google.com/file/d/box_{item['tweet_id']}/view",
                        "files": [
                            {
                                "filename": f"{item['tweet_id']}.mp4",
                                "file_id": f"box_{item['tweet_id']}",
                                "web_view_link": f"https://drive.google.com/file/d/box_{item['tweet_id']}/view",
                                "size_bytes": 1000,
                            }
                        ],
                        "total_bytes": 1000,
                    }
                )
            return 0

        box_drv.exec_handler = box_exec
        box_ctrl = BoxController(cfg_off, self.store, driver=box_drv, sleep_fn=self.clock.sleep, time_fn=self.clock.time)

        downloader = mock.MagicMock()
        stage = self.cfg.temp_dir / "stage_light"
        stage.mkdir(parents=True, exist_ok=True)
        local_f = stage / "101.mp4"
        local_f.write_bytes(b"ok")
        downloader.download_tweet.return_value = ([local_f], stage)

        uploader = mock.MagicMock()
        uploader.upload_and_verify.return_value = [
            FakeUploadedRecord(
                filename="101.mp4",
                file_id="fid_101",
                web_view_link="https://drive.google.com/file/d/fid_101/view",
            )
        ]

        scheduler = Scheduler(
            cfg_off,
            store=self.store,
            downloader=downloader,
            uploader=uploader,
            box_controller=box_ctrl,
            altare_driver=altare_drv,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
            self.assertFalse(scheduler.probe_altare_health(now=self.clock.time(), force=True))
            self.assertIsNone(scheduler.dispatch_altare_batch_if_ready(now=self.clock.time()))
            # Advance past heavy_batch_max_wait_sec (1800s) so scattered heavy task flushes to Box on tick
            self.clock.now += 1805.0
            self.store.set_state("next_incremental_sync_at", str(self.clock.time() + 3600))
            tick = scheduler.run_tick(now=self.clock.time())

        self.assertEqual(altare_drv.calls, [])
        self.assertIsNone(tick["altare_result"])
        self.assertEqual(tick["light_dispatched"], 1)
        self.assertTrue(self.store.is_tweet_completed("101"))
        self.assertTrue(self.store.is_tweet_completed("102"))
        self.assertIn("exec_batch:1", box_drv.calls)


class AltareOverflowStickinessAndCapTests(unittest.TestCase):
    """Scenarios 2, 3, 4: Light overflow, stickiness, protected isolation, proxy/cookies, batch byte cap."""

    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.cfg = _make_cfg(self.base, altare_light_overflow_threshold=3)
        self.store = QueueStore(self.cfg.queue_db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def _complete_all_exec(self, manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
        for item in manifest["tasks"]:
            tid_str = str(item["tweet_id"])
            on_event(
                {
                    "type": "tweet_completed",
                    "batch_id": manifest["batch_id"],
                    "task_id": item["task_id"],
                    "tweet_id": tid_str,
                    "username": item["username"],
                    "drive_primary_url": f"https://drive.google.com/file/d/fid_{tid_str}/view",
                    "files": [
                        {
                            "filename": f"{tid_str}.mp4",
                            "file_id": f"fid_{tid_str}",
                            "web_view_link": f"https://drive.google.com/file/d/fid_{tid_str}/view",
                            "size_bytes": 1000,
                        }
                    ],
                    "total_bytes": 1000,
                }
            )
        return 0

    def test_light_overflow_on_low_flexus_disk_headroom(self) -> None:
        self.store.enqueue_tweet_task("pub_a", "2001", is_heavy=False)
        self.store.enqueue_tweet_task("pub_b", "2002", is_heavy=False)

        drv = FakeAltareDriver()
        drv.exec_handler = self._complete_all_exec
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            altare_driver=drv,
            uploader=mock.MagicMock(),
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        # Free space 512 MiB < 2048 MiB -> Flexus has no headroom
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(20480, 512)):
            self.assertEqual(scheduler.dispatch_light_tasks(now=self.clock.time()), 0)
            res = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time())

        assert res is not None
        self.assertEqual(res["dispatched"], 2)
        self.assertEqual(res["completed_tweets"], 2)
        self.assertTrue(self.store.is_tweet_completed("2001"))
        self.assertTrue(self.store.is_tweet_completed("2002"))

    def test_light_overflow_on_queue_backlog_threshold(self) -> None:
        self.store.enqueue_tweet_task("pub_1", "3001", is_heavy=False)
        self.store.enqueue_tweet_task("pub_2", "3002", is_heavy=False)

        drv = FakeAltareDriver()
        drv.exec_handler = self._complete_all_exec
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            altare_driver=drv,
            uploader=mock.MagicMock(),
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        # 2 tasks < threshold(3) and headroom OK -> no overflow to Altare
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
            res_under = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time())
        self.assertIsNone(res_under)

        # 3rd task reaches threshold(3) -> overflow to Altare
        self.store.enqueue_tweet_task("pub_3", "3003", is_heavy=False)
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
            res_over = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time())

        assert res_over is not None
        self.assertEqual(res_over["dispatched"], 3)
        self.assertEqual(res_over["completed_tweets"], 3)

    def test_account_stickiness_pin_map_and_deterministic_hash(self) -> None:
        # 1) compute_sticky_node precedence & deterministic hashing
        self.assertEqual(
            compute_sticky_node(
                "vip_user",
                protected=True,
                account_node_map={"vip_user": "altare"},
                existing_pin="altare",
                prefer_node="altare",
            ),
            "flexus",
        )
        self.assertEqual(
            compute_sticky_node(
                "alice",
                protected=False,
                account_node_map={"alice": "altare"},
                existing_pin="flexus",
            ),
            "altare",
        )
        self.assertEqual(
            compute_sticky_node("alice", protected=False, existing_pin="flexus", prefer_node="altare"),
            "flexus",
        )
        # Deterministic hash yields consistent flexus/altare across calls and covers both nodes
        nodes_seen = {compute_sticky_node(f"user_{i}") for i in range(40)}
        self.assertEqual(nodes_seen, {"flexus", "altare"})
        self.assertEqual(compute_sticky_node("user_7"), compute_sticky_node("user_7"))

        # 2) DB pinned_node & XDL_ACCOUNT_NODE_MAP stickiness across Flexus & Altare
        cfg = _make_cfg(
            self.base,
            account_node_map={"map_alt": "altare", "map_flx": "flexus"},
        )
        self.store.upsert_account("pin_alt")
        self.store.pin_account_node("pin_alt", "altare")
        self.store.upsert_account("pin_flx")
        self.store.pin_account_node("pin_flx", "flexus")

        t_pin_alt = self.store.enqueue_tweet_task("pin_alt", "4001", is_heavy=False)
        t_map_alt = self.store.enqueue_tweet_task("map_alt", "4002", is_heavy=False)
        t_pin_flx_heavy = self.store.enqueue_tweet_task("pin_flx", "4003", is_heavy=True, heavy_reason="4k")
        t_map_flx_heavy = self.store.enqueue_tweet_task("map_flx", "4004", is_heavy=True, heavy_reason="4k")
        t_free_light = self.store.enqueue_tweet_task("free_user", "4005", is_heavy=False)
        assert all(x is not None for x in (t_pin_alt, t_map_alt, t_pin_flx_heavy, t_map_flx_heavy, t_free_light))

        # Flexus light claim excludes altare-pinned & map_alt, claims free_user and pins free_user -> flexus
        claimed_flx = self.store.claim_next_light_task(
            worker_node="flexus",
            include_backfill=False,
            exclude_altare_pinned=True,
            protected_accounts=cfg.protected_accounts,
            account_node_map=cfg.account_node_map,
            allow_flexus_only_heavy=True,
            altare_batch_max_bytes=cfg.altare_batch_max_bytes,
            now=self.clock.time(),
        )
        assert claimed_flx is not None
        self.assertEqual(claimed_flx["id"], t_free_light)
        self.assertEqual(self.store.get_account_pinned_node("free_user"), "flexus")

        # Subsequent heavy task for free_user stays on Flexus, NEVER Altare
        t_free_heavy = self.store.enqueue_tweet_task("free_user", "4006", is_heavy=True, heavy_reason="4k")
        assert t_free_heavy is not None

        # Altare claims pin_alt & map_alt ONLY; skips pin_flx, map_flx, and free_user
        bid, alt_claimed, _ = self.store.claim_batch_for_altare(
            account_node_map=cfg.account_node_map,
            protected_accounts=cfg.protected_accounts,
            include_light_overflow=False,
            now=self.clock.time(),
        )
        self.assertIsNotNone(bid)
        self.assertEqual({t["id"] for t in alt_claimed}, {t_pin_alt, t_map_alt})
        self.assertEqual(self.store.get_account_pinned_node("map_alt"), "altare")

        # pin_flx, map_flx, free_user heavy tasks remain on Flexus
        for tid in (t_pin_flx_heavy, t_map_flx_heavy, t_free_heavy):
            row = self.store._conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()
            assert row is not None
            self.assertEqual(row["status"], TaskStatus.PENDING_HEAVY.value)

    def test_protected_accounts_strictly_stay_on_flexus(self) -> None:
        cfg = _make_cfg(
            self.base,
            protected_accounts={"prot_env"},
            account_node_map={"prot_env": "altare", "prot_db": "altare"},
        )
        self.store.upsert_account("prot_db", protected=True)
        # Attempt to pre-pin prot_db to altare; protected must always override!
        self.store.pin_account_node("prot_db", "altare", only_if_unpinned=False)

        t_env_heavy = self.store.enqueue_tweet_task("prot_env", "5001", is_heavy=True, heavy_reason="4k")
        t_db_heavy = self.store.enqueue_tweet_task("prot_db", "5002", is_heavy=True, heavy_reason="4k")
        t_db_light = self.store.enqueue_tweet_task("prot_db", "5003", is_heavy=False)
        assert t_env_heavy and t_db_heavy and t_db_light

        drv = FakeAltareDriver()
        drv.exec_handler = self._complete_all_exec
        scheduler = Scheduler(
            cfg,
            store=self.store,
            altare_driver=drv,
            uploader=mock.MagicMock(),
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        # Even with low disk headroom forcing overflow, protected accounts must NOT go to Altare
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 100)):
            res = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time(), force=True)
        self.assertIsNone(res)
        self.assertEqual(drv.manifests, [])

        # Flexus can claim both light and heavy tasks of protected accounts when Box is disabled
        claimed_ids: set[int] = set()
        for _ in range(3):
            c = self.store.claim_next_light_task(
                worker_node="flexus",
                include_backfill=False,
                exclude_altare_pinned=True,
                protected_accounts=cfg.protected_accounts,
                account_node_map=cfg.account_node_map,
                allow_flexus_only_heavy=True,
                altare_batch_max_bytes=cfg.altare_batch_max_bytes,
                now=self.clock.time(),
            )
            if c is not None:
                claimed_ids.add(int(c["id"]))
        self.assertEqual(claimed_ids, {t_env_heavy, t_db_heavy, t_db_light})

    def test_proxy_router_altare_always_none(self) -> None:
        self.store.upsert_account("prot_db", protected=True)
        cfg_box = _make_cfg(
            self.base,
            node_role="box",
            hk_proxy_enabled=True,
            hk_proxy_local_direct=False,
            hk_proxy_host="183.87.153.212",
            hk_proxy_port=10808,
            protected_accounts={"prot_env"},
        )
        router = ProxyRouter(cfg_box, store=self.store)

        # Sanity: Box uses HK proxy for protected accounts
        self.assertEqual(router.resolve_proxy("prot_env", node="box"), "http://183.87.153.212:10808")
        # Altare ALWAYS returns None regardless of protected status or force_proxy=True
        self.assertIsNone(router.resolve_proxy("prot_env", node="altare"))
        self.assertIsNone(router.resolve_proxy("prot_db", node="altare"))
        self.assertIsNone(router.resolve_proxy("prot_env", force_proxy=True, node="altare"))
        self.assertIsNone(router.resolve_proxy("pub_user", force_proxy=True, node="altare:us-1"))

        cfg_alt = _make_cfg(
            self.base,
            node_role="altare",
            hk_proxy_enabled=True,
            hk_proxy_local_direct=False,
            protected_accounts={"prot_env"},
        )
        self.assertIsNone(ProxyRouter(cfg_alt, store=self.store).resolve_proxy("prot_env", force_proxy=True))

    def test_cookies_b_materialization_0600_and_redaction(self) -> None:
        netscape_b = (
            "# Netscape HTTP Cookie File\n"
            ".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\taltare_secret_auth_tok_987654\n"
            ".x.com\tTRUE\t/\tTRUE\t2147483647\tct0\taltare_secret_ct0_tok_654321\n"
        )
        b64_b = base64.b64encode(netscape_b.encode("utf-8")).decode("ascii")
        nonexistent_env = self.base / "no.env"
        cfg = load_config(
            env_path=nonexistent_env,
            environ={
                "XDL_HOME": str(self.base / "alt_home"),
                "XDL_NODE_ROLE": "altare",
                "X_COOKIES_TXT_B": b64_b,
                "X_COOKIE_AUTH_TOKEN": "flexus_set_a_token_111111",
                "X_COOKIE_CT0": "flexus_set_a_ct0_222222",
            },
        )
        chmod_calls: list[tuple[Path, int]] = []
        orig_chmod = os.chmod

        def spy_chmod(path: Any, mode: int, *args: Any, **kwargs: Any) -> None:
            chmod_calls.append((Path(path), mode))
            orig_chmod(path, mode, *args, **kwargs)

        with mock.patch("os.chmod", side_effect=spy_chmod):
            cookie_path = materialize_cookies_file(cfg)

        assert cookie_path is not None
        self.assertEqual(cookie_path, cfg.xdl_home / "runtime_cookies_altare.txt")
        self.assertFalse((cfg.xdl_home / "runtime_cookies.txt").exists())
        self.assertEqual(cookie_path.read_text(encoding="utf-8"), netscape_b)
        self.assertIn((cookie_path, 0o600), chmod_calls)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(cookie_path.stat().st_mode), 0o600)

        # Redaction covers raw X_COOKIES_TXT_B as well as extracted auth_token / ct0
        scrubbed = redact_text(
            f"b={b64_b} auth_token=altare_secret_auth_tok_987654 ct0=altare_secret_ct0_tok_654321"
        )
        self.assertNotIn(b64_b, scrubbed)
        self.assertNotIn("altare_secret_auth_tok_987654", scrubbed)
        self.assertNotIn("altare_secret_ct0_tok_654321", scrubbed)

        # Raw Netscape X_COOKIES_TXT_B also supported on altare; Flexus never writes runtime_cookies_altare.txt
        cfg_flexus = load_config(
            env_path=nonexistent_env,
            environ={
                "XDL_HOME": str(self.base / "flx_home"),
                "XDL_NODE_ROLE": "flexus",
                "X_COOKIES_TXT_B": netscape_b,
                "X_COOKIE_AUTH_TOKEN": "flexus_set_a_token_111111",
                "X_COOKIE_CT0": "flexus_set_a_ct0_222222",
            },
        )
        flx_cookie = materialize_cookies_file(cfg_flexus)
        self.assertEqual(flx_cookie, cfg_flexus.xdl_home / "runtime_cookies.txt")
        self.assertFalse((cfg_flexus.xdl_home / "runtime_cookies_altare.txt").exists())

    def test_batch_byte_cap_and_oversized_task_skipped_with_warning(self) -> None:
        cfg = _make_cfg(self.base, altare_batch_max_bytes=1000, box_enabled=False)
        t_over = self.store.enqueue_tweet_task(
            "alice", "6001", is_heavy=True, heavy_reason="huge", estimated_bytes=1500
        )
        t_1 = self.store.enqueue_tweet_task(
            "alice", "6002", is_heavy=True, heavy_reason="4k", estimated_bytes=600
        )
        t_2 = self.store.enqueue_tweet_task(
            "alice", "6003", is_heavy=True, heavy_reason="4k", estimated_bytes=500
        )
        t_3 = self.store.enqueue_tweet_task(
            "alice", "6004", is_heavy=True, heavy_reason="4k", estimated_bytes=400
        )
        assert t_over and t_1 and t_2 and t_3

        drv = FakeAltareDriver()
        drv.exec_handler = self._complete_all_exec
        scheduler = Scheduler(
            cfg,
            store=self.store,
            altare_driver=drv,
            uploader=mock.MagicMock(),
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        with (
            mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)),
            self.assertLogs("xdl.scheduler", level="WARNING") as logs,
        ):
            res1 = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time())

        assert res1 is not None
        self.assertEqual(res1["skipped_oversized"], 1)
        self.assertTrue(any("oversized" in msg.lower() and "flexus" in msg.lower() for msg in logs.output))

        # Batch 1 packs t_1(600) + t_3(400) = 1000 <= 1000
        batch1_ids = [item["task_id"] for item in drv.manifests[0]["tasks"]]
        self.assertEqual(batch1_ids, [t_1, t_3])
        self.assertLessEqual(sum(item["estimated_bytes"] for item in drv.manifests[0]["tasks"]), 1000)

        # Batch 2 picks up t_2(500)
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
            res2 = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time())
        assert res2 is not None
        self.assertEqual([item["task_id"] for item in drv.manifests[1]["tasks"]], [t_2])

        # Oversized task remains PENDING_HEAVY for Flexus
        row_over = self.store._conn.execute("SELECT status FROM tasks WHERE id = ?", (t_over,)).fetchone()
        assert row_over is not None
        self.assertEqual(row_over["status"], TaskStatus.PENDING_HEAVY.value)

        flexus_claim = self.store.claim_next_light_task(
            worker_node="flexus",
            include_backfill=False,
            exclude_altare_pinned=True,
            protected_accounts=cfg.protected_accounts,
            account_node_map=cfg.account_node_map,
            allow_flexus_only_heavy=True,
            altare_batch_max_bytes=cfg.altare_batch_max_bytes,
            now=self.clock.time(),
        )
        assert flexus_claim is not None
        self.assertEqual(flexus_claim["id"], t_over)


class WorkerDiskHeadroomAndEnospcTests(unittest.TestCase):
    """Scenarios 5 & 6: Pre-download disk headroom, immediate stage cleanup, and ENOSPC classification."""

    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.cfg = _make_cfg(self.base, node_role="altare", disk_min_free_mb=2048)
        self.store = QueueStore(self.cfg.queue_db_path)
        self.clock = FakeClock()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def test_worker_low_disk_skips_download_and_scheduler_marks_disk_low_retryable(self) -> None:
        tid = self.store.enqueue_tweet_task("alice", "7001", is_heavy=True, heavy_reason="4k")
        assert tid is not None

        downloader = mock.MagicMock()
        uploader = mock.MagicMock()
        events: list[dict[str, Any]] = []

        manifest = {
            "batch_id": "b_low_disk",
            "tasks": [{"task_id": tid, "task_type": "tweet", "username": "alice", "tweet_id": "7001"}],
            "heartbeat_interval_sec": 0,
        }
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(15360, 512)):
            rc = run_manifest(
                manifest,
                self.cfg,
                emit_fn=events.append,
                downloader=downloader,
                uploader=uploader,
                proxy_router=ProxyRouter(self.cfg),
            )

        self.assertEqual(rc, 2)
        downloader.download_tweet.assert_not_called()
        uploader.upload_and_verify.assert_not_called()

        fail_events = [e for e in events if e.get("type") == "tweet_failed"]
        self.assertEqual(len(fail_events), 1)
        fev = fail_events[0]
        self.assertEqual(fev["error_type"], "disk_low")
        self.assertTrue(fev["reassign"])
        self.assertFalse(fev["permanent"])
        self.assertTrue(fev["skipped"])
        self.assertNotIn("权限受限", fev["error_message"])

        # Feed the real worker event into Scheduler.dispatch_altare_batch_if_ready
        drv = FakeAltareDriver()
        drv.exec_handler = lambda m, on_ev, t: (on_ev({**fev, "batch_id": m["batch_id"]}), 2)[1]
        scheduler = Scheduler(
            _make_cfg(self.base, node_role="flexus", altare_enabled=True),
            store=self.store,
            altare_driver=drv,
            uploader=mock.MagicMock(),
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
            res = scheduler.dispatch_altare_batch_if_ready(now=self.clock.time())
        assert res is not None
        self.assertEqual(res["failed_tweets"], 1)

        row = self.store._conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
        assert row is not None
        self.assertEqual(row["status"], TaskStatus.FAILED_RETRYABLE.value)
        self.assertEqual(row["last_error_type"], ErrorType.DISK_LOW.value)
        self.assertEqual(row["assigned_node"], "")
        self.assertIsNotNone(self.store.get_state("altare_disk_low_until"))

    def test_worker_deletes_stage_dir_immediately_after_verified_upload(self) -> None:
        observed_exists_during_upload: list[bool] = []
        created_stages: list[Path] = []

        class RealStageDownloader:
            def __init__(self, temp_dir: Path) -> None:
                self.temp_dir = temp_dir

            def download_tweet(self, **kwargs: Any) -> tuple[list[Path], Path]:
                stage = self.temp_dir / f"stage_{kwargs['tweet_id']}"
                stage.mkdir(parents=True, exist_ok=True)
                f = stage / f"{kwargs['tweet_id']}.mp4"
                f.write_bytes(b"video_bytes")
                created_stages.append(stage)
                return [f], stage

            @staticmethod
            def cleanup_stage_dir(stage_dir: Path) -> None:
                shutil.rmtree(stage_dir, ignore_errors=True)

        class VerifyingUploader:
            def upload_and_verify(self, local_files: list[Path], **kwargs: Any) -> list[FakeUploadedRecord]:
                observed_exists_during_upload.append(local_files[0].parent.exists())
                return [
                    FakeUploadedRecord(
                        filename=local_files[0].name,
                        file_id="fid_7002",
                        web_view_link="https://drive.google.com/file/d/fid_7002/view",
                    )
                ]

        events: list[dict[str, Any]] = []
        manifest = {
            "batch_id": "b_stage_cleanup",
            "tasks": [{"task_id": 1, "task_type": "tweet", "username": "alice", "tweet_id": "7002"}],
            "heartbeat_interval_sec": 0,
        }
        with mock.patch("shutil.disk_usage", return_value=_disk_usage(15360, 8192)):
            rc = run_manifest(
                manifest,
                self.cfg,
                emit_fn=events.append,
                downloader=RealStageDownloader(self.cfg.temp_dir),
                uploader=VerifyingUploader(),
                proxy_router=ProxyRouter(self.cfg),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(observed_exists_during_upload, [True])
        self.assertEqual(len(created_stages), 1)
        self.assertFalse(created_stages[0].exists())

    def test_enospc_classification_variants_and_mixed_403_text(self) -> None:
        self.assertTrue(is_disk_full_error(OSError(errno.ENOSPC, "No space left on device")))
        self.assertTrue(is_disk_full_error("[Errno 28] No space left on device"))
        self.assertFalse(is_disk_full_error("googleapi: Error 403: storageQuotaExceeded"))

        cases = [
            "OSError: [Errno 28] No space left on device",
            "ffmpeg failed: No space left on device while writing output",
            "HTTP 403 Forbidden: protected tweet; [Errno 28] No space left on device",
            "AuthorizationError: 403 protected account | No space left on device",
        ]
        for msg in cases:
            et, _, _ = classify_download_error(msg, used_proxy=False)
            self.assertEqual(et, ErrorType.DISK_LOW, msg)
            self.assertNotEqual(et, ErrorType.PROTECTED_ACCOUNT_BLOCKED, msg)

        drive_et, _ = classify_drive_error("[Errno 28] No space left on device")
        self.assertEqual(drive_et, ErrorType.DISK_LOW)

        # Pure 403/protected without ENOSPC still classifies as PROTECTED_ACCOUNT_BLOCKED
        prot_et, _, _ = classify_download_error("403 You are unable to view this Tweet (protected)")
        self.assertEqual(prot_et, ErrorType.PROTECTED_ACCOUNT_BLOCKED)

        # Worker _classify_exception treats ENOSPC OSError as retryable DISK_LOW
        exc_et, _, _, perm = _classify_exception(
            OSError(errno.ENOSPC, "No space left on device"),
            uploading=False,
            used_proxy=False,
        )
        self.assertEqual(exc_et, ErrorType.DISK_LOW)
        self.assertFalse(perm)


class LeaseRecoveryAndMigrationTests(unittest.TestCase):
    """Scenarios 7 & 8: Atomic WAL claiming, lease extension, disconnect recovery, idempotency, schema migration."""

    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.cfg = _make_cfg(self.base, altare_lease_sec=300, backoff_net_base_sec=30)

    def tearDown(self) -> None:
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def test_atomic_claim_prevents_duplicate_claims_across_two_wal_stores(self) -> None:
        db_path = self.cfg.queue_db_path
        store_a = QueueStore(db_path)
        store_b = QueueStore(db_path)
        try:
            tids = [
                store_a.enqueue_tweet_task("alice", f"800{i}", is_heavy=True, heavy_reason="4k", estimated_bytes=1024)
                for i in range(6)
            ]
            assert all(t is not None for t in tids)

            barrier = threading.Barrier(2)

            def worker_claim(st: QueueStore) -> list[int]:
                barrier.wait(timeout=5.0)
                _, claimed, _ = st.claim_batch_for_altare(max_tasks=10, lease_sec=300)
                return [int(t["id"]) for t in claimed]

            with ThreadPoolExecutor(max_workers=2) as pool:
                fut_a = pool.submit(worker_claim, store_a)
                fut_b = pool.submit(worker_claim, store_b)
                claimed_a = fut_a.result(timeout=10.0)
                claimed_b = fut_b.result(timeout=10.0)

            self.assertEqual(set(claimed_a) & set(claimed_b), set())
            self.assertEqual(set(claimed_a) | set(claimed_b), set(tids))
        finally:
            store_a.close()
            store_b.close()

    def test_heartbeat_extends_lease_and_mid_batch_disconnect_recovers_and_completes(self) -> None:
        store = QueueStore(self.cfg.queue_db_path)
        clock = FakeClock()
        try:
            t1 = store.enqueue_tweet_task("alice", "8101", is_heavy=True, heavy_reason="4k")
            t2 = store.enqueue_tweet_task("alice", "8102", is_heavy=True, heavy_reason="4k")
            assert t1 is not None and t2 is not None
            store.set_state("next_incremental_sync_at", str(clock.time() + 10_000))

            drv = FakeAltareDriver()
            uploader = mock.MagicMock()
            scheduler = Scheduler(
                self.cfg,
                store=store,
                altare_driver=drv,
                uploader=uploader,
                time_fn=clock.time,
                sleep_fn=clock.sleep,
            )

            observed_t2_leases: list[tuple[float, float]] = []

            def disconnect_exec(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
                # Initial heartbeat at t0 + 20s extends lease
                clock.now += 20.0
                on_event({"type": "heartbeat", "batch_id": manifest["batch_id"], "node": "altare", "ts": clock.now})
                row_hb = store._conn.execute(
                    "SELECT lease_until, heartbeat_at FROM tasks WHERE id = ?", (t2,)
                ).fetchone()
                assert row_hb is not None
                observed_t2_leases.append((float(row_hb["lease_until"]), float(row_hb["heartbeat_at"])))

                # Advance 40s, complete t1, then SSH disconnects with rc=255 before t2 finishes
                clock.now += 40.0
                on_event(
                    {
                        "type": "tweet_completed",
                        "batch_id": manifest["batch_id"],
                        "task_id": t1,
                        "tweet_id": "8101",
                        "username": "alice",
                        "drive_primary_url": "https://drive.google.com/file/d/fid_8101/view",
                        "files": [
                            {
                                "filename": "8101.mp4",
                                "file_id": "fid_8101",
                                "web_view_link": "https://drive.google.com/file/d/fid_8101/view",
                                "size_bytes": 5000,
                            }
                        ],
                        "total_bytes": 5000,
                    }
                )
                row_after_ev = store._conn.execute(
                    "SELECT lease_until, heartbeat_at FROM tasks WHERE id = ?", (t2,)
                ).fetchone()
                assert row_after_ev is not None
                observed_t2_leases.append((float(row_after_ev["lease_until"]), float(row_after_ev["heartbeat_at"])))
                return 255

            drv.exec_handler = disconnect_exec
            with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
                res1 = scheduler.dispatch_altare_batch_if_ready(now=clock.time())

            assert res1 is not None
            self.assertFalse(res1["ok"])
            self.assertEqual(res1["exit_code"], 255)
            self.assertEqual(res1["completed_tweets"], 1)
            self.assertEqual(res1["unhandled"], 1)
            self.assertGreater(observed_t2_leases[1][0], observed_t2_leases[0][0])
            self.assertGreater(observed_t2_leases[1][1], observed_t2_leases[0][1])

            # t2 remains DISPATCHED_ALTARE with active lease
            row_t2 = store._conn.execute("SELECT * FROM tasks WHERE id = ?", (t2,)).fetchone()
            assert row_t2 is not None
            self.assertEqual(row_t2["status"], TaskStatus.DISPATCHED_ALTARE.value)
            self.assertEqual(row_t2["assigned_node"], "altare")

            # Startup recovery BEFORE lease expiry must preserve DISPATCHED_ALTARE
            rec_early = scheduler.startup_recover()
            self.assertEqual(rec_early["expired_leases_reclaimed"]["reclaimed"], 0)
            self.assertEqual(rec_early["recovered"]["total_recovered"], 0)
            row_t2_still = store._conn.execute("SELECT status FROM tasks WHERE id = ?", (t2,)).fetchone()
            assert row_t2_still is not None
            self.assertEqual(row_t2_still["status"], TaskStatus.DISPATCHED_ALTARE.value)

            # Advance past lease_until -> reclaim_expired_leases reclaims t2 with retry_count+1 and backoff
            clock.now = float(row_t2["lease_until"]) + 5.0
            rec_late = scheduler.startup_recover()
            self.assertEqual(rec_late["expired_leases_reclaimed"]["reclaimed"], 1)
            row_t2_reclaimed = store._conn.execute("SELECT * FROM tasks WHERE id = ?", (t2,)).fetchone()
            assert row_t2_reclaimed is not None
            self.assertEqual(row_t2_reclaimed["status"], TaskStatus.FAILED_RETRYABLE.value)
            self.assertEqual(row_t2_reclaimed["assigned_node"], "")
            self.assertEqual(row_t2_reclaimed["retry_count"], 1)
            self.assertIsNotNone(row_t2_reclaimed["next_retry_at"])

            # Subsequent tick after backoff redispatches t2 to completion
            clock.now = float(row_t2_reclaimed["next_retry_at"]) + 1.0

            def complete_t2_exec(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
                for item in manifest["tasks"]:
                    on_event(
                        {
                            "type": "tweet_completed",
                            "batch_id": manifest["batch_id"],
                            "task_id": item["task_id"],
                            "tweet_id": item["tweet_id"],
                            "username": item["username"],
                            "drive_primary_url": f"https://drive.google.com/file/d/fid_{item['tweet_id']}/view",
                            "files": [
                                {
                                    "filename": f"{item['tweet_id']}.mp4",
                                    "file_id": f"fid_{item['tweet_id']}",
                                    "web_view_link": f"https://drive.google.com/file/d/fid_{item['tweet_id']}/view",
                                    "size_bytes": 5000,
                                }
                            ],
                            "total_bytes": 5000,
                        }
                    )
                return 0

            drv.exec_handler = complete_t2_exec
            with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
                tick = scheduler.run_tick(now=clock.time())

            assert tick["altare_result"] is not None
            self.assertTrue(tick["altare_result"]["ok"])
            self.assertEqual(tick["altare_result"]["completed_tweets"], 1)
            self.assertTrue(store.is_tweet_completed("8101"))
            self.assertTrue(store.is_tweet_completed("8102"))
            self.assertEqual(store.summary()["completed_tweets"], 2)
        finally:
            store.close()

    def test_duplicate_tweet_completed_ndjson_is_idempotent(self) -> None:
        store = QueueStore(self.cfg.queue_db_path)
        clock = FakeClock()
        try:
            tid = store.enqueue_tweet_task("alice", "8201", is_heavy=True, heavy_reason="4k")
            assert tid is not None

            drv = FakeAltareDriver()
            uploader = mock.MagicMock()

            def dup_exec(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
                ev = {
                    "type": "tweet_completed",
                    "batch_id": manifest["batch_id"],
                    "task_id": tid,
                    "tweet_id": "8201",
                    "username": "alice",
                    "drive_primary_url": "https://drive.google.com/file/d/fid_8201/view",
                    "files": [
                        {
                            "filename": "8201.mp4",
                            "file_id": "fid_8201",
                            "web_view_link": "https://drive.google.com/file/d/fid_8201/view",
                            "size_bytes": 4096,
                        }
                    ],
                    "total_bytes": 4096,
                }
                on_event(dict(ev))
                on_event(dict(ev))
                return 0

            drv.exec_handler = dup_exec
            scheduler = Scheduler(
                self.cfg,
                store=store,
                altare_driver=drv,
                uploader=uploader,
                time_fn=clock.time,
                sleep_fn=clock.sleep,
            )
            with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
                res = scheduler.dispatch_altare_batch_if_ready(now=clock.time())

            assert res is not None
            self.assertEqual(res["completed_tweets"], 1)
            uploader.sync_legacy_ledger.assert_called_once()
            cnt = store._conn.execute("SELECT COUNT(*) FROM completed_tweets WHERE tweet_id = '8201'").fetchone()[0]
            self.assertEqual(cnt, 1)
        finally:
            store.close()

    def test_legacy_schema_migration_idempotency(self) -> None:
        legacy_db = self.base / "legacy_queue.sqlite3"
        conn = sqlite3.connect(str(legacy_db))
        try:
            conn.executescript(
                """
                CREATE TABLE accounts (
                    username TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL DEFAULT '',
                    protected INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    media_type TEXT NOT NULL DEFAULT 'all',
                    max_duration INTEGER NOT NULL DEFAULT 0,
                    backfill_completed INTEGER NOT NULL DEFAULT 0,
                    last_tweet_id TEXT NOT NULL DEFAULT '',
                    last_synced_at TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE batches (
                    batch_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    worker_node TEXT NOT NULL DEFAULT '',
                    task_count INTEGER NOT NULL DEFAULT 0,
                    estimated_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    dispatched_at TEXT,
                    completed_at TEXT
                );
                CREATE TABLE tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_kind TEXT NOT NULL DEFAULT 'tweet',
                    dedupe_key TEXT NOT NULL UNIQUE,
                    username TEXT NOT NULL,
                    tweet_id TEXT NOT NULL DEFAULT '',
                    tweet_url TEXT NOT NULL DEFAULT '',
                    tweet_created_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    priority INTEGER NOT NULL DEFAULT 100,
                    is_heavy INTEGER NOT NULL DEFAULT 0,
                    heavy_reason TEXT NOT NULL DEFAULT '',
                    estimated_bytes INTEGER NOT NULL DEFAULT 0,
                    media_count INTEGER NOT NULL DEFAULT 0,
                    max_width INTEGER NOT NULL DEFAULT 0,
                    max_height INTEGER NOT NULL DEFAULT 0,
                    batch_id TEXT REFERENCES batches(batch_id),
                    assigned_node TEXT NOT NULL DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 5,
                    next_retry_at REAL,
                    last_error_type TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    started_at TEXT,
                    completed_at TEXT
                );
                CREATE TABLE completed_tweets (
                    tweet_id TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    tweet_url TEXT NOT NULL DEFAULT '',
                    tweet_created_at TEXT NOT NULL DEFAULT '',
                    drive_primary_url TEXT NOT NULL CHECK(drive_primary_url != ''),
                    files_json TEXT NOT NULL DEFAULT '[]',
                    file_count INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    completed_by TEXT NOT NULL DEFAULT '',
                    completed_at TEXT NOT NULL
                );
                CREATE TABLE scheduler_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                INSERT INTO accounts (username, display_name, protected, enabled, created_at, updated_at)
                VALUES ('legacy_user', 'Legacy', 1, 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO tasks (task_kind, dedupe_key, username, tweet_id, status, is_heavy, created_at, updated_at)
                VALUES ('tweet', 'tweet:111', 'legacy_user', '111', 'PENDING_HEAVY', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO completed_tweets (tweet_id, username, drive_primary_url, completed_by, completed_at)
                VALUES ('100', 'legacy_user', 'https://drive.google.com/file/d/leg100/view', 'sg1', '2026-01-01T00:00:00Z')
                """
            )
            conn.execute(
                """
                INSERT INTO scheduler_state (key, value, updated_at)
                VALUES ('box_status', 'sleeping', '2026-01-01T00:00:00Z')
                """
            )
            conn.commit()
        finally:
            conn.close()

        # Open QueueStore multiple times to prove idempotent migration & zero data loss
        for _ in range(3):
            st = QueueStore(legacy_db)
            try:
                task_cols = {r["name"] for r in st._conn.execute("PRAGMA table_info(tasks)").fetchall()}
                acct_cols = {r["name"] for r in st._conn.execute("PRAGMA table_info(accounts)").fetchall()}
                self.assertIn("lease_until", task_cols)
                self.assertIn("heartbeat_at", task_cols)
                self.assertIn("pinned_node", acct_cols)

                idx_names = {
                    r["name"]
                    for r in st._conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                self.assertIn("idx_tasks_lease_until", idx_names)
                self.assertIn("idx_tasks_assigned_node_status", idx_names)

                acct = st.get_account("legacy_user")
                assert acct is not None
                self.assertEqual(acct["display_name"], "Legacy")
                self.assertEqual(acct["pinned_node"], "")
                self.assertTrue(st.is_tweet_completed("100"))
                self.assertEqual(st.get_state("box_status"), "sleeping")
                self.assertEqual(len(st.get_pending_heavy_tasks()), 1)
            finally:
                st.close()


class GuiNodesAndCliTests(unittest.TestCase):
    """Scenario 10 & CLI: GUI /api/nodes, /api/nodes/altare/pause, snapshot()['workerNodes'], and xdl.cli altare."""

    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.xdl_home = self.base / "xdl_home"
        self.xdl_home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.xdl_home / "queue.sqlite3"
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

    def tearDown(self) -> None:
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

    def test_gui_nodes_endpoints_pause_toggle_and_inflight_completion(self) -> None:
        now_ts = time.time()
        store = QueueStore(self.db_path)
        try:
            store.set_state("flexus_last_heartbeat_at", str(now_ts))
            store.upsert_account("prot_u", protected=True)
            store.enqueue_tweet_task("prot_u", "9101", is_heavy=False)
            store.enqueue_tweet_task("pub_u", "9102", is_heavy=True, heavy_reason="4k")
            t_done = store.enqueue_tweet_task("pub_u", "9103", is_heavy=True, heavy_reason="4k")
            assert t_done is not None
            store.complete_tweet_task(
                t_done,
                drive_primary_url="https://drive.google.com/file/d/fid_9103/view",
                files=[
                    {
                        "filename": "9103.mp4",
                        "file_id": "fid_9103",
                        "web_view_link": "https://drive.google.com/file/d/fid_9103/view",
                        "size_bytes": 1000,
                    }
                ],
                completed_by="altare",
            )
            store._conn.execute("UPDATE tasks SET assigned_node = 'altare' WHERE id = ?", (t_done,))
            store._conn.commit()
        finally:
            store.close()

        env_patch = {
            "XDL_HOME": str(self.xdl_home),
            "XDL_QUEUE_DB_PATH": str(self.db_path),
            "XDL_ALTARE_ENABLED": "true",
            "XDL_ALTARE_SSH_HOST": "altare.example.test",
            "XDL_ALTARE_SSH_PORT": "25428",
            "XDL_ALTARE_SSH_USER": "deploy",
            "XDL_ALTARE_LEASE_SEC": "900",
            "PROTECTED_ACCOUNTS": "prot_u",
        }
        fake_drv = FakeAltareDriver()
        fake_drv.ping_result = True

        with (
            mock.patch.dict(os.environ, env_patch),
            mock.patch("xdl.box_controller.create_altare_driver", return_value=fake_drv),
        ):
            app = xdl_gui.AppState(
                state_file=xdl_gui.STATE_FILE,
                cloud_mode=False,
                require_auth=False,
                start_background=False,
            )
            server = xdl_gui.serve(app, host="127.0.0.1", port=0)
            try:
                port = server.server_address[1]
                base_url = f"http://127.0.0.1:{port}"

                # 1) snapshot()['workerNodes'] reports Flexus & Altare counts & heartbeat
                snap = app.snapshot()
                wn = snap["workerNodes"]
                self.assertTrue(wn["altareEnabled"])
                self.assertFalse(wn["altarePaused"])
                self.assertEqual(wn["nodes"]["flexus"]["counts"]["pending"], 1)
                self.assertTrue(wn["nodes"]["flexus"]["lastHeartbeatAt"])
                self.assertEqual(wn["nodes"]["altare"]["counts"]["pending"], 1)
                self.assertEqual(wn["nodes"]["altare"]["counts"]["completed"], 1)

                # 2) GET /api/nodes and GET /api/nodes?ping=1
                with urllib.request.urlopen(f"{base_url}/api/nodes", timeout=5) as resp:
                    nodes_body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(nodes_body["nodes"]["altare"]["status"], "offline")

                with urllib.request.urlopen(f"{base_url}/api/nodes?ping=1", timeout=5) as resp:
                    ping_body = json.loads(resp.read().decode("utf-8"))
                self.assertIn("ping", fake_drv.calls)
                self.assertTrue(ping_body["nodes"]["altare"]["online"])
                self.assertEqual(ping_body["nodes"]["altare"]["status"], "online")
                self.assertTrue(ping_body["nodes"]["altare"]["lastHeartbeatAt"])

                # 3) POST /api/nodes/altare/pause toggles altare_dispatch_paused in DB
                req_pause = urllib.request.Request(
                    f"{base_url}/api/nodes/altare/pause",
                    data=json.dumps({"paused": True}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req_pause, timeout=5) as resp:
                    pause_body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(pause_body["altarePaused"])
                self.assertTrue(pause_body["state"]["workerNodes"]["altarePaused"])

                # Verify pause blocks new Altare dispatches without killing an in-flight batch
                cfg = load_config(env_path=self.base / "none.env")
                sched_store = QueueStore(self.db_path)
                try:
                    self.assertEqual(sched_store.get_state("altare_dispatch_paused"), "true")
                    sched = Scheduler(
                        cfg,
                        store=sched_store,
                        altare_driver=fake_drv,
                        uploader=mock.MagicMock(),
                    )
                    # New dispatch blocked when paused
                    self.assertIsNone(sched.dispatch_altare_batch_if_ready())

                    # Resume -> in-flight batch starts, gets paused mid-flight, and still completes cleanly
                    req_resume = urllib.request.Request(
                        f"{base_url}/api/nodes/altare/pause",
                        data=json.dumps({"paused": False}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req_resume, timeout=5) as resp:
                        resume_body = json.loads(resp.read().decode("utf-8"))
                    self.assertFalse(resume_body["altarePaused"])

                    def inflight_pause_exec(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
                        # Simulate user clicking pause in GUI while batch is already running
                        p_req = urllib.request.Request(
                            f"{base_url}/api/nodes/altare/pause",
                            data=json.dumps({"paused": True}).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urllib.request.urlopen(p_req, timeout=5) as r2:
                            self.assertTrue(json.loads(r2.read().decode("utf-8"))["altarePaused"])
                        for item in manifest["tasks"]:
                            on_event(
                                {
                                    "type": "tweet_completed",
                                    "batch_id": manifest["batch_id"],
                                    "task_id": item["task_id"],
                                    "tweet_id": item["tweet_id"],
                                    "username": item["username"],
                                    "drive_primary_url": f"https://drive.google.com/file/d/fid_{item['tweet_id']}/view",
                                    "files": [
                                        {
                                            "filename": f"{item['tweet_id']}.mp4",
                                            "file_id": f"fid_{item['tweet_id']}",
                                            "web_view_link": f"https://drive.google.com/file/d/fid_{item['tweet_id']}/view",
                                            "size_bytes": 1000,
                                        }
                                    ],
                                    "total_bytes": 1000,
                                }
                            )
                        return 0

                    fake_drv.exec_handler = inflight_pause_exec
                    with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
                        batch_res = sched.dispatch_altare_batch_if_ready()
                    assert batch_res is not None
                    self.assertTrue(batch_res["ok"])
                    self.assertEqual(batch_res["completed_tweets"], 1)
                    self.assertTrue(sched_store.is_tweet_completed("9102"))
                    self.assertEqual(sched_store.get_state("altare_dispatch_paused"), "true")
                finally:
                    sched_store.close()
            finally:
                server.shutdown()
                server.server_close()
                app.stop.set()

    def test_altare_cli_subcommands(self) -> None:
        cfg = _make_cfg(self.base)
        store = QueueStore(cfg.queue_db_path)
        drv = FakeAltareDriver()
        clock = FakeClock()
        sched = Scheduler(
            cfg,
            store=store,
            altare_driver=drv,
            uploader=mock.MagicMock(),
            time_fn=clock.time,
            sleep_fn=clock.sleep,
        )
        try:
            def run_cli(*argv: str) -> tuple[int, Any]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["--json", *argv], cfg=cfg, scheduler=sched)
                return rc, json.loads(buf.getvalue())

            rc, out = run_cli("altare", "ping")
            self.assertEqual(rc, 0)
            self.assertTrue(out["ok"])
            self.assertEqual(out["altare_status"], "online")

            rc, out = run_cli("altare", "pause")
            self.assertEqual(rc, 0)
            self.assertTrue(out["dispatch_paused"])

            rc, out = run_cli("altare", "status")
            self.assertEqual(rc, 0)
            self.assertTrue(out["dispatch_paused"])
            self.assertEqual(out["ssh_port"], 25428)

            rc, out = run_cli("altare", "resume")
            self.assertEqual(rc, 0)
            self.assertFalse(out["dispatch_paused"])

            rc, out = run_cli("status")
            self.assertEqual(rc, 0)
            self.assertIn("altare", out)
            self.assertIn("nodes", out)
            self.assertTrue(out["altare"]["enabled"])

            store.enqueue_tweet_task("alice", "9201", is_heavy=True, heavy_reason="4k")
            drv.exec_handler = lambda m, on_ev, t: (
                on_ev(
                    {
                        "type": "tweet_completed",
                        "batch_id": m["batch_id"],
                        "task_id": m["tasks"][0]["task_id"],
                        "tweet_id": "9201",
                        "username": "alice",
                        "drive_primary_url": "https://drive.google.com/file/d/fid_9201/view",
                        "files": [
                            {
                                "filename": "9201.mp4",
                                "file_id": "fid_9201",
                                "web_view_link": "https://drive.google.com/file/d/fid_9201/view",
                                "size_bytes": 1000,
                            }
                        ],
                        "total_bytes": 1000,
                    }
                ),
                0,
            )[1]
            with mock.patch("shutil.disk_usage", return_value=_disk_usage(40960, 10240)):
                rc, out = run_cli("altare", "flush")
            self.assertEqual(rc, 0)
            self.assertTrue(out["ok"])
            self.assertEqual(out["completed_tweets"], 1)
        finally:
            store.close()


class DeployScriptsAndDocsHygieneTests(unittest.TestCase):
    """Scenario 11: Deploy scripts LF-only, no systemctl, run_batch.sh exports, docs hygiene."""

    def test_deploy_scripts_and_docs_hygiene(self) -> None:
        deploy_dir = ROOT_DIR / "deploy" / "altare"
        for name in ("install.sh", "run_batch.sh", "update.sh"):
            script_path = deploy_dir / name
            self.assertTrue(script_path.is_file(), f"Missing {script_path}")
            raw_bytes = script_path.read_bytes()
            self.assertNotIn(b"\r", raw_bytes, f"{name} must use LF-only line endings")
            text = raw_bytes.decode("utf-8")
            self.assertNotIn("systemctl", text.lower(), f"{name} must not reference systemctl")

        run_batch_text = (deploy_dir / "run_batch.sh").read_text(encoding="utf-8")
        self.assertIn('export XDL_NODE_ROLE="altare"', run_batch_text)
        self.assertIn('export HK_PROXY_ENABLED="false"', run_batch_text)

        doc_path = ROOT_DIR / "docs" / "altare-worker.md"
        self.assertTrue(doc_path.is_file(), "docs/altare-worker.md must exist")
        doc_text = doc_path.read_text(encoding="utf-8")
        self.assertGreater(len(doc_text.strip()), 200)

        # Ensure no real secrets or private keys were committed in docs or deploy scripts
        secret_patterns = (
            re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
            re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}"),
            re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"),
            re.compile(r"(?i)\bauth_token\s*=\s*[0-9a-f]{24,}\b"),
            re.compile(r"(?i)\bct0\s*=\s*[0-9a-f]{24,}\b"),
            re.compile(r"https?://[^/\s:@]+:[^/\s@]{6,}@\d+\.\d+\.\d+\.\d+"),
        )
        for path in (doc_path, deploy_dir / "install.sh", deploy_dir / "run_batch.sh", deploy_dir / "update.sh"):
            content = path.read_text(encoding="utf-8")
            for pat in secret_patterns:
                self.assertIsNone(pat.search(content), f"Potential real secret matched {pat.pattern} in {path}")


if __name__ == "__main__":
    unittest.main()
