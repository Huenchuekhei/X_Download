"""Comprehensive unit tests for BoxController, Box worker, sg-1 Scheduler, and CLI."""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from unittest import mock

from xdl.box_controller import (
    BoxController,
    HttpBoxDriver,
    SimularCliBoxDriver,
    SshBoxDriver,
    create_box_driver,
)
from xdl.cli import main as cli_main
from xdl.config import AppConfig
from xdl.db import QueueStore, TaskStatus
from xdl.errors import BoxLifecycleError, DownloadError, DriveUploadError, ErrorType
from xdl.proxy_router import ProxyRouter
from xdl.redact import GLOBAL_REDACTOR
from xdl.scheduler import Scheduler
from xdl.worker import run_manifest


@dataclass
class FakeProbedTweet:
    tweet_id: str
    username: str
    tweet_url: str
    tweet_date: str = "2026-12-05T12:00:00Z"
    media: list[dict[str, Any]] = field(default_factory=list)
    estimated_bytes: int = 1024
    is_4k: bool = False
    max_width: int = 1920
    max_height: int = 1080


@dataclass
class FakeClassificationResult:
    tier: str
    reasons: list[str]
    total_tweets: int
    total_bytes: int
    has_4k: bool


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


class FakeBoxDriver:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.ping_result: bool = True
        self.status_value: str = "sleeping"
        self.wake_error: Exception | None = None
        self.sleep_failures_remaining: int = 0
        self.exec_handler: Callable[[dict[str, Any], Callable[[dict[str, Any]], None], int], int] | None = None

    def wake(self, timeout_sec: int) -> None:
        self.calls.append(f"wake:{timeout_sec}")
        if self.wake_error is not None:
            raise self.wake_error
        self.status_value = "running"

    def sleep(self) -> None:
        self.calls.append("sleep")
        if self.sleep_failures_remaining > 0:
            self.sleep_failures_remaining -= 1
            raise RuntimeError("transient sleep failure")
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


class FakeClock:
    def __init__(self, initial: float = 1_700_000_000.0) -> None:
        self.now = float(initial)
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, sec: float) -> None:
        self.sleeps.append(float(sec))
        self.now += float(sec)


def _make_cfg(base: Path, **overrides: Any) -> AppConfig:
    defaults: dict[str, Any] = {
        "xdl_home": base / "xdl_home",
        "temp_dir": base / "tmp",
        "log_dir": base / "logs",
        "queue_db_path": base / "xdl_home" / "queue.sqlite3",
        "rclone_config_path": base / "xdl_home" / "rclone.conf",
        "box_enabled": True,
        "box_driver": "cli",
        "box_name": "main",
        "box_token": "cb_super_secret_box_token_12345",
        "box_wake_timeout_sec": 120,
        "box_max_awake_sec": 3600,
        "box_sleep_retry_max": 3,
        "box_keepalive_interval_days": 12.0,
        "box_keepalive_hold_sec": 30,
        "box_worker_concurrency": 4,
        "sg1_concurrency": 2,
        "sync_interval_hours": 6.0,
        "heavy_count_threshold": 20,
        "heavy_size_mb_threshold": 500,
        "heavy_batch_short_wait_sec": 300,
        "heavy_batch_max_wait_sec": 1800,
        "disk_min_free_mb": 1,
        "hk_proxy_enabled": True,
        "hk_proxy_host": "183.87.153.212",
        "hk_proxy_port": 10808,
    }
    defaults.update(overrides)
    return AppConfig(**defaults)


class BoxLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.cfg = _make_cfg(self.base)
        self.store = QueueStore(self.cfg.queue_db_path)
        self.clock = FakeClock()
        self.driver = FakeBoxDriver()

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def test_heavy_batch_wake_live_ndjson_commit_and_immediate_sleep(self) -> None:
        t1 = self.store.enqueue_tweet_task("alice", "1001", is_heavy=True, heavy_reason="4k")
        t2 = self.store.enqueue_tweet_task("alice", "1002", is_heavy=True, heavy_reason="4k")
        assert t1 is not None and t2 is not None

        box_ctrl = BoxController(
            self.cfg,
            self.store,
            driver=self.driver,
            sleep_fn=self.clock.sleep,
            time_fn=self.clock.time,
        )
        uploader = mock.MagicMock()
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            box_controller=box_ctrl,
            uploader=uploader,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        observed_live_commit: list[bool] = []

        def fake_exec(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
            self.assertEqual(self.store.get_state("box_status"), "running")
            for item in manifest["tasks"]:
                tid_str = item["tweet_id"]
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
                                "size_bytes": 5000,
                            }
                        ],
                        "total_bytes": 5000,
                    }
                )
                # Must be committed immediately while exec_batch is still running
                observed_live_commit.append(self.store.is_tweet_completed(tid_str))
            self.clock.now += 42.0
            return 0

        self.driver.exec_handler = fake_exec

        result = scheduler.dispatch_heavy_batch_if_ready(now=self.clock.time(), sync_round_just_finished=True)
        assert result is not None
        self.assertTrue(result["ok"])
        self.assertEqual(result["completed_tweets"], 2)
        self.assertEqual(observed_live_commit, [True, True])
        self.assertEqual(self.driver.calls, ["wake:120", "exec_batch:2", "sleep"])
        # Zero idle wait after batch
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.store.get_state("box_status"), "sleeping")
        self.assertAlmostEqual(float(self.store.get_state("box_total_awake_seconds_month") or "0"), 42.0, places=2)
        self.assertEqual(uploader.sync_legacy_ledger.call_count, 2)

    def test_mid_batch_exception_keeps_completed_requeues_rest_and_still_sleeps(self) -> None:
        t1 = self.store.enqueue_tweet_task("alice", "2001", is_heavy=True, heavy_reason="4k")
        t2 = self.store.enqueue_tweet_task("alice", "2002", is_heavy=True, heavy_reason="4k")
        t3 = self.store.enqueue_tweet_task("alice", "2003", is_heavy=True, heavy_reason="4k")
        assert t1 is not None and t2 is not None and t3 is not None

        box_ctrl = BoxController(
            self.cfg,
            self.store,
            driver=self.driver,
            sleep_fn=self.clock.sleep,
            time_fn=self.clock.time,
        )
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            box_controller=box_ctrl,
            uploader=mock.MagicMock(),
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        # Simulate sleep needing 2 retries before succeeding
        self.driver.sleep_failures_remaining = 2

        def crashing_exec(manifest: dict[str, Any], on_event: Callable[[dict[str, Any]], None], timeout_sec: int) -> int:
            first = manifest["tasks"][0]
            on_event(
                {
                    "type": "tweet_completed",
                    "batch_id": manifest["batch_id"],
                    "task_id": first["task_id"],
                    "tweet_id": first["tweet_id"],
                    "username": first["username"],
                    "drive_primary_url": "https://drive.google.com/file/d/fid_2001/view",
                    "files": [
                        {
                            "filename": "2001.mp4",
                            "file_id": "fid_2001",
                            "web_view_link": "https://drive.google.com/file/d/fid_2001/view",
                            "size_bytes": 1234,
                        }
                    ],
                    "total_bytes": 1234,
                }
            )
            raise RuntimeError("SSH transport disconnected mid-batch")

        self.driver.exec_handler = crashing_exec

        result = scheduler.dispatch_heavy_batch_if_ready(now=self.clock.time(), force=True)
        assert result is not None
        self.assertFalse(result["ok"])
        self.assertEqual(result["completed_tweets"], 1)
        self.assertEqual(result["requeued"], 2)

        # Completed tweet stays COMPLETED
        self.assertTrue(self.store.is_tweet_completed("2001"))
        self.assertFalse(self.store.is_tweet_completed("2002"))
        self.assertFalse(self.store.is_tweet_completed("2003"))

        # Unfinished tasks are returned to PENDING_HEAVY (never stranded in DISPATCHED_BOX)
        pending = self.store.get_pending_heavy_tasks()
        self.assertEqual({t["tweet_id"] for t in pending}, {"2002", "2003"})

        # finally still ran sleep_with_retry and put Box to sleep
        self.assertEqual(self.store.get_state("box_status"), "sleeping")
        self.assertEqual(self.driver.calls.count("sleep"), 3)
        self.assertEqual(self.clock.sleeps, [1.0, 2.0])

    def test_startup_orphan_box_recovery_calls_sleep(self) -> None:
        self.store.set_state("box_status", "running")
        t1 = self.store.enqueue_tweet_task("alice", "3001", is_heavy=True)
        assert t1 is not None
        self.store.claim_heavy_batch_for_box(max_count=5)

        orphan_task_stage = self.cfg.temp_dir / "task_orphan_999"
        orphan_task_stage.mkdir(parents=True, exist_ok=True)
        (orphan_task_stage / "partial.part").write_text("junk", encoding="utf-8")

        orphan_stage = self.cfg.temp_dir / "xdl_stage_orphan_999"
        orphan_stage.mkdir(parents=True, exist_ok=True)
        (orphan_stage / "partial.part").write_text("junk", encoding="utf-8")

        box_ctrl = BoxController(
            self.cfg,
            self.store,
            driver=self.driver,
            sleep_fn=self.clock.sleep,
            time_fn=self.clock.time,
        )
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            box_controller=box_ctrl,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        rec = scheduler.startup_recover()
        self.assertTrue(rec["orphan_box_slept"])
        self.assertEqual(rec["recovered"]["requeued_heavy"], 1)
        self.assertEqual(self.driver.calls, ["sleep"])
        self.assertEqual(self.store.get_state("box_status"), "sleeping")
        self.assertFalse(orphan_task_stage.exists())
        self.assertFalse(orphan_stage.exists())

    def test_keepalive_14_day_guard_skip_trigger_and_failure(self) -> None:
        box_ctrl = BoxController(
            self.cfg,
            self.store,
            driver=self.driver,
            sleep_fn=self.clock.sleep,
            time_fn=self.clock.time,
        )
        t0 = 1_700_000_000.0
        self.store.set_state("box_status", "sleeping")
        self.store.set_state("box_last_wake_at", str(t0))

        # Day 11 -> skip
        res_day11 = box_ctrl.check_and_run_keepalive(now=t0 + 11 * 86400)
        self.assertFalse(res_day11["triggered"])
        self.assertEqual(self.driver.calls, [])

        # Day 12 -> triggers wake -> ping -> hold 30s -> sleep
        res_day12 = box_ctrl.check_and_run_keepalive(now=t0 + 12 * 86400)
        self.assertTrue(res_day12["triggered"])
        self.assertTrue(res_day12["ok"])
        self.assertEqual(self.driver.calls, ["wake:120", "ping", "sleep"])
        self.assertEqual(self.clock.sleeps, [30.0])
        self.assertEqual(self.store.get_state("box_status"), "sleeping")
        self.assertEqual(self.store.get_state("box_keepalive_fail_count"), "0")
        new_wake = float(self.store.get_state("box_last_wake_at") or "0")
        self.assertEqual(new_wake, t0 + 12 * 86400)

        # Day 24 with failing ping -> increments fail count, STILL sleeps, does NOT advance box_last_wake_at
        self.driver.calls.clear()
        self.clock.sleeps.clear()
        self.driver.ping_result = False
        res_fail = box_ctrl.check_and_run_keepalive(now=new_wake + 12 * 86400)
        self.assertTrue(res_fail["triggered"])
        self.assertFalse(res_fail["ok"])
        self.assertEqual(self.driver.calls, ["wake:120", "ping", "sleep"])
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.store.get_state("box_status"), "sleeping")
        self.assertEqual(self.store.get_state("box_keepalive_fail_count"), "1")
        self.assertEqual(float(self.store.get_state("box_last_wake_at") or "0"), new_wake)

    def test_heavy_batching_windows_large_vs_scattered_4k(self) -> None:
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            box_controller=BoxController(self.cfg, self.store, driver=self.driver),
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )
        t0 = 1_700_000_000.0

        self.assertEqual(scheduler.should_flush_heavy_batch([], now=t0), (False, ""))

        # Scattered 4K: 3 items < 20 and < 500MB
        scattered = [
            {"id": i, "task_kind": "tweet", "estimated_bytes": 50_000_000, "created_at_ts": t0}
            for i in range(1, 4)
        ]
        # At 300s without round end -> waits
        self.assertEqual(
            scheduler.should_flush_heavy_batch(scattered, now=t0 + 300, sync_round_just_finished=False),
            (False, ""),
        )
        # Round end -> flushes immediately
        ok_round, reason_round = scheduler.should_flush_heavy_batch(
            scattered, now=t0 + 300, sync_round_just_finished=True
        )
        self.assertTrue(ok_round)
        self.assertEqual(reason_round, "scattered_round_end")
        # At 1800s without round end -> flushes
        ok_max, reason_max = scheduler.should_flush_heavy_batch(
            scattered, now=t0 + 1800, sync_round_just_finished=False
        )
        self.assertTrue(ok_max)
        self.assertEqual(reason_max, "scattered_max_wait")

        # Large batch: 20 items -> waits at 299s, flushes at 300s
        large_20 = [
            {"id": i, "task_kind": "tweet", "estimated_bytes": 1_000_000, "created_at_ts": t0}
            for i in range(1, 21)
        ]
        self.assertEqual(
            scheduler.should_flush_heavy_batch(large_20, now=t0 + 299, sync_round_just_finished=False),
            (False, ""),
        )
        ok_300, reason_300 = scheduler.should_flush_heavy_batch(
            large_20, now=t0 + 300, sync_round_just_finished=False
        )
        self.assertTrue(ok_300)
        self.assertEqual(reason_300, "large_batch_short_wait")

        # Backfill task is also treated as large batch (flushes at 300s or round end)
        backfill_only = [{"id": 99, "task_kind": "backfill", "estimated_bytes": 0, "created_at_ts": t0}]
        self.assertEqual(
            scheduler.should_flush_heavy_batch(backfill_only, now=t0 + 300, sync_round_just_finished=False)[0],
            True,
        )

    def test_scheduler_6h_sync_light_concurrency_strict_drive_gate_and_429_backoff(self) -> None:
        self.store.upsert_account("alice", enabled=True)
        self.store.mark_account_backfill_completed("alice", completed=True)
        self.store.upsert_account("newbie", enabled=True)  # backfill_completed == 0

        probe_calls: list[str] = []

        def fake_probe(
            username: str,
            cfg: AppConfig,
            *,
            completed_tweet_ids: set[str],
            proxy_url: str | None = None,
            cookies_file: Path | None = None,
            limit: int = 0,
        ) -> list[FakeProbedTweet]:
            probe_calls.append(username)
            return [
                FakeProbedTweet(
                    tweet_id=f"400{i}",
                    username=username,
                    tweet_url=f"https://x.com/{username}/status/400{i}",
                    estimated_bytes=1000,
                )
                for i in range(1, 7)
            ]

        def fake_classify(
            tweets: list[FakeProbedTweet],
            cfg: AppConfig,
            *,
            is_new_account_backfill: bool = False,
        ) -> FakeClassificationResult:
            return FakeClassificationResult(
                tier="light",
                reasons=[],
                total_tweets=len(tweets),
                total_bytes=sum(t.estimated_bytes for t in tweets),
                has_4k=False,
            )

        conc_lock = threading.Lock()
        active_workers = 0
        peak_workers = 0
        cleanup_order: list[str] = []
        fail_429_once = {"flag": False}
        invalid_drive_for = {"4006"}

        class MockDownloader:
            def download_tweet(
                self,
                *,
                username: str,
                tweet_id: str,
                tweet_url: str,
                task_id: int,
                proxy_url: str | None = None,
                cookies_file: Path | None = None,
                media_type: str = "all",
                max_duration: int = 0,
            ) -> tuple[list[Path], Path]:
                nonlocal active_workers, peak_workers
                with conc_lock:
                    active_workers += 1
                    peak_workers = max(peak_workers, active_workers)
                try:
                    time.sleep(0.02)
                    if fail_429_once["flag"] and tweet_id == "4004":
                        raise DownloadError(
                            ErrorType.RATE_LIMIT_429,
                            "HTTP 429 Too Many Requests; Retry-After: 240",
                            retry_after_sec=240,
                        )
                    stage = self.base_dir / f"xdl_stage_{tweet_id}"
                    stage.mkdir(parents=True, exist_ok=True)
                    f = stage / f"{tweet_id}.mp4"
                    f.write_bytes(b"video-data")
                    return [f], stage
                finally:
                    with conc_lock:
                        active_workers -= 1

            def __init__(self, base_dir: Path) -> None:
                self.base_dir = base_dir

            @staticmethod
            def cleanup_stage_dir(stage_dir: Path) -> None:
                cleanup_order.append(f"cleanup:{stage_dir.name}")
                shutil.rmtree(stage_dir, ignore_errors=True)

        class MockUploader:
            def __init__(self, store: QueueStore) -> None:
                self.store = store
                self.ledger_calls: list[str] = []

            def upload_and_verify(
                self,
                local_files: list[Path],
                *,
                username: str,
                tweet_id: str,
                tweet_date: str = "",
            ) -> list[FakeUploadedRecord]:
                if tweet_id in invalid_drive_for:
                    # Missing web_view_link -> strict Drive gate must reject
                    return [FakeUploadedRecord(filename=f"{tweet_id}.mp4", file_id="fid_bad", web_view_link="")]
                return [
                    FakeUploadedRecord(
                        filename=f"{tweet_id}.mp4",
                        file_id=f"fid_{tweet_id}",
                        web_view_link=f"https://drive.google.com/file/d/fid_{tweet_id}/view",
                    )
                ]

            def sync_legacy_ledger(self, username: str, tweet_id: str, records: list[Any]) -> None:
                # Strict Drive gate: DB must ALREADY have completed_tweet before ledger sync & cleanup
                assert self.store.is_tweet_completed(tweet_id)
                cleanup_order.append(f"ledger:{tweet_id}")
                self.ledger_calls.append(tweet_id)

        dl = MockDownloader(self.cfg.temp_dir)
        ul = MockUploader(self.store)
        box_ctrl = BoxController(self.cfg, self.store, driver=self.driver, sleep_fn=self.clock.sleep, time_fn=self.clock.time)
        scheduler = Scheduler(
            self.cfg,
            store=self.store,
            downloader=dl,
            uploader=ul,
            box_controller=box_ctrl,
            probe_fn=fake_probe,
            classify_fn=fake_classify,
            time_fn=self.clock.time,
            sleep_fn=self.clock.sleep,
        )

        # Tick 1 at t0: syncs alice (5 light) + newbie (1 backfill in PENDING_HEAVY), dispatches <=2 light
        t0 = 1_700_000_000.0
        self.clock.now = t0
        tick1 = scheduler.run_tick(now=t0, async_sync=False)
        self.assertEqual(probe_calls, ["alice"])
        self.assertEqual(tick1["light_dispatched"], 2)
        self.assertLessEqual(peak_workers, 2)
        self.assertEqual(float(self.store.get_state("next_incremental_sync_at") or "0"), t0 + 6 * 3600)

        # Backfill was flushed at round end -> Box woke & slept
        self.assertIsNotNone(tick1["heavy_result"])
        self.assertEqual(self.driver.calls, ["wake:120", "exec_batch:1", "sleep"])

        # Tick 2 at t0 + 1h: sync NOT due yet (6h cadence), dispatches 4003 and 4004
        tick2 = scheduler.run_tick(now=t0 + 3600)
        self.assertIsNone(tick2["sync_result"])
        self.assertEqual(probe_calls, ["alice"])  # not re-probed
        self.assertEqual(tick2["light_dispatched"], 2)

        # Next batch runs 4005 and 4006, with 429 triggered on 4005
        fail_429_once["flag"] = True
        self.clock.now = t0 + 7200
        # Trigger 429 on 4005 by temporarily adding it to 429 trigger
        orig_dl = dl.download_tweet

        def dl_with_429(**kw: Any) -> tuple[list[Path], Path]:
            if fail_429_once["flag"] and kw["tweet_id"] == "4005":
                fail_429_once["flag"] = False
                raise DownloadError(
                    ErrorType.RATE_LIMIT_429,
                    "HTTP 429 Too Many Requests; Retry-After: 240",
                    retry_after_sec=240,
                )
            return orig_dl(**kw)

        dl.download_tweet = dl_with_429  # type: ignore[method-assign]
        dispatched_429 = scheduler.dispatch_light_tasks(now=self.clock.now)
        self.assertEqual(dispatched_429, 2)
        self.assertTrue(self.store.is_tweet_completed("4003"))
        self.assertFalse(self.store.is_tweet_completed("4005"))

        # Cooldown must be set because 4005 hit 429
        cooldown_until = float(self.store.get_state("x_cooldown_until") or "0")
        self.assertGreaterEqual(cooldown_until, self.clock.now + 240.0)

        # During cooldown, dispatch_light_tasks returns 0
        self.assertEqual(scheduler.dispatch_light_tasks(now=self.clock.now + 10), 0)

        # After cooldown expires & retry promoted, 4005 completes while 4006 failed strict Drive gate
        self.clock.now = cooldown_until + 300.0
        self.store.promote_due_retries(now=self.clock.now)
        scheduler.dispatch_light_tasks(now=self.clock.now)
        self.assertTrue(self.store.is_tweet_completed("4005"))
        self.assertFalse(self.store.is_tweet_completed("4006"))
        self.assertNotIn("4006", ul.ledger_calls)
        self.assertFalse((self.cfg.temp_dir / "xdl_stage_4006").exists())

        # Verify strict order for 4001: ledger happened BEFORE cleanup
        self.assertLess(cleanup_order.index("ledger:4001"), cleanup_order.index("cleanup:xdl_stage_4001"))

        # At t0 + 6h: incremental sync triggers again
        self.clock.now = t0 + 6 * 3600
        tick_6h = scheduler.run_tick(now=self.clock.now, async_sync=False)
        self.assertIsNotNone(tick_6h["sync_result"])
        self.assertEqual(probe_calls, ["alice", "alice"])


class DriverWorkerAndCliTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.cfg = _make_cfg(self.base, box_cli_bin="npx @simular-ai/box")

    def tearDown(self) -> None:
        self._tmp.cleanup()
        GLOBAL_REDACTOR.clear()

    def test_simular_cli_driver_env_only_token_and_ndjson_streaming(self) -> None:
        drv = create_box_driver(self.cfg)
        self.assertIsInstance(drv, SimularCliBoxDriver)
        self.assertIsInstance(create_box_driver(_make_cfg(self.base, box_driver="http")), HttpBoxDriver)
        self.assertIsInstance(create_box_driver(_make_cfg(self.base, box_driver="ssh")), SshBoxDriver)

        seen_cmds: list[list[str]] = []
        seen_envs: list[dict[str, str]] = []

        def fake_run(cmd: list[str], **kwargs: Any) -> mock.MagicMock:
            seen_cmds.append(cmd)
            seen_envs.append(kwargs["env"])
            # Token must NEVER appear in CLI arguments
            self.assertNotIn(self.cfg.box_token, " ".join(cmd))
            self.assertEqual(kwargs["env"].get("BOX_TOKEN"), self.cfg.box_token)
            res = mock.MagicMock()
            res.returncode = 0
            if "ls" in cmd:
                res.stdout = json.dumps([{"name": "main", "status": "running"}])
            else:
                res.stdout = "ok\n"
            res.stderr = ""
            return res

        with mock.patch("subprocess.run", side_effect=fake_run):
            drv.wake(60)
            self.assertEqual(drv.status(), "running")
            self.assertTrue(drv.ping())
            drv.sleep()

        self.assertEqual(seen_cmds[0], ["npx", "@simular-ai/box", "wake", "main"])
        self.assertEqual(seen_cmds[1], ["npx", "@simular-ai/box", "ls", "--json"])

        # Streaming exec_batch
        events: list[dict[str, Any]] = []

        class FakeProc:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                seen_cmds.append(args[0])
                seen_envs.append(kwargs["env"])
                self.stdin = io.StringIO()
                self.stdout = io.StringIO(
                    '{"type": "tweet_completed", "tweet_id": "99"}\n'
                    '{"type": "tweet_completed", "tweet_id": "100"}\n'
                )
                self.stderr = io.StringIO("")
                self.returncode = 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

            def kill(self) -> None:
                pass

        with mock.patch("subprocess.Popen", FakeProc):
            rc = drv.exec_batch({"batch_id": "b1", "tasks": []}, events.append, timeout_sec=120)

        self.assertEqual(rc, 0)
        self.assertEqual([e["tweet_id"] for e in events], ["99", "100"])
        self.assertNotIn(self.cfg.box_token, " ".join(seen_cmds[-1]))
        self.assertEqual(seen_envs[-1].get("BOX_TOKEN"), self.cfg.box_token)

    def test_worker_run_manifest_tweet_and_backfill_partial_failure(self) -> None:
        used_proxies: list[tuple[str, str | None]] = []
        cleaned_stages: list[Path] = []

        class WorkerDownloader:
            def __init__(self, temp_dir: Path) -> None:
                self.temp_dir = temp_dir

            def download_tweet(
                self,
                *,
                username: str,
                tweet_id: str,
                tweet_url: str,
                task_id: Any,
                proxy_url: str | None = None,
                cookies_file: Path | None = None,
                media_type: str = "all",
                max_duration: int = 0,
            ) -> tuple[list[Path], Path]:
                used_proxies.append((tweet_id, proxy_url))
                stage = self.temp_dir / f"stage_{tweet_id}"
                stage.mkdir(parents=True, exist_ok=True)
                if tweet_id == "bad1":
                    raise DownloadError(ErrorType.NOT_FOUND_404, "404 tweet deleted")
                f = stage / f"{tweet_id}.mp4"
                f.write_bytes(b"mp4")
                return [f], stage

            @staticmethod
            def cleanup_stage_dir(stage_dir: Path) -> None:
                cleaned_stages.append(stage_dir)
                shutil.rmtree(stage_dir, ignore_errors=True)

        class WorkerUploader:
            def upload_and_verify(
                self,
                local_files: list[Path],
                *,
                username: str,
                tweet_id: str,
                tweet_date: str = "",
            ) -> list[FakeUploadedRecord]:
                if tweet_id == "bad_ul":
                    raise DriveUploadError(ErrorType.DRIVE_LINK_VERIFY_FAILED, "missing link")
                return [
                    FakeUploadedRecord(
                        filename=f"{tweet_id}.mp4",
                        file_id=f"fid_{tweet_id}",
                        web_view_link=f"https://drive.google.com/file/d/fid_{tweet_id}/view",
                    )
                ]

        def fake_probe(
            username: str,
            cfg: AppConfig,
            *,
            completed_tweet_ids: set[str],
            proxy_url: str | None = None,
            cookies_file: Path | None = None,
            limit: int = 0,
        ) -> list[FakeProbedTweet]:
            self.assertIn("skip_me", completed_tweet_ids)
            return [
                FakeProbedTweet(tweet_id="bf1", username=username, tweet_url=f"https://x.com/{username}/status/bf1"),
            ]

        events: list[dict[str, Any]] = []
        manifest = {
            "batch_id": "b_worker_1",
            "tasks": [
                {"task_id": 1, "task_type": "tweet", "username": "prot_user", "tweet_id": "ok1", "use_proxy": True},
                {"task_id": 2, "task_type": "tweet", "username": "pub_user", "tweet_id": "bad1", "use_proxy": False},
                {"task_id": 3, "task_type": "tweet", "username": "pub_user", "tweet_id": "bad_ul", "use_proxy": False},
                {
                    "task_id": 4,
                    "task_type": "account_backfill",
                    "username": "pub_user",
                    "use_proxy": False,
                    "completed_tweet_ids": ["skip_me"],
                },
            ],
        }
        rc = run_manifest(
            manifest,
            self.cfg,
            emit_fn=events.append,
            downloader=WorkerDownloader(self.cfg.temp_dir),
            uploader=WorkerUploader(),
            probe_fn=fake_probe,
            proxy_router=ProxyRouter(self.cfg),
        )
        # Partial failure -> exit code 2
        self.assertEqual(rc, 2)

        by_type = {}
        for ev in events:
            by_type.setdefault(ev["type"], []).append(ev)

        self.assertEqual({e["tweet_id"] for e in by_type["tweet_completed"]}, {"ok1", "bf1"})
        self.assertEqual({e["tweet_id"] for e in by_type["tweet_failed"]}, {"bad1", "bad_ul"})
        bad1_ev = next(e for e in by_type["tweet_failed"] if e["tweet_id"] == "bad1")
        self.assertTrue(bad1_ev["permanent"])
        self.assertEqual(len(by_type["backfill_completed"]), 1)

        proxy_map = dict(used_proxies)
        self.assertEqual(proxy_map["ok1"], "http://183.87.153.212:10808")
        self.assertIsNone(proxy_map["bad1"])
        self.assertIsNone(proxy_map["bad_ul"])
        self.assertIsNone(proxy_map["bf1"])
        # Every returned stage dir (ok1, bad_ul, bf1) cleaned up in finally
        self.assertEqual(len(cleaned_stages), 3)
        self.assertTrue(all(not p.exists() for p in cleaned_stages))

    def test_cli_subcommands(self) -> None:
        store = QueueStore(self.cfg.queue_db_path)
        driver = FakeBoxDriver()
        clock = FakeClock()
        box_ctrl = BoxController(self.cfg, store, driver=driver, sleep_fn=clock.sleep, time_fn=clock.time)
        scheduler = Scheduler(
            self.cfg,
            store=store,
            box_controller=box_ctrl,
            probe_fn=lambda *a, **kw: [],
            time_fn=clock.time,
            sleep_fn=clock.sleep,
        )
        try:
            def run_cli(*argv: str) -> tuple[int, Any]:
                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(["--json", *argv], cfg=self.cfg, scheduler=scheduler)
                return rc, json.loads(buf.getvalue())

            rc, out = run_cli("account", "add", "@alice", "--protected")
            self.assertEqual(rc, 0)
            self.assertEqual(out["username"], "alice")
            self.assertEqual(out["protected"], 1)

            rc, out = run_cli("account", "list")
            self.assertEqual(rc, 0)
            self.assertEqual(out["count"], 1)

            rc, out = run_cli("status")
            self.assertEqual(rc, 0)
            self.assertEqual(out["queue"]["accounts"], 1)
            self.assertIn("node", out)
            self.assertTrue(out["node"]["box_token_configured"])
            self.assertNotIn("cb_super_secret_box_token_12345", json.dumps(out))

            with mock.patch(
                "xdl.cli.seed_store_from_drive",
                return_value={"ok": True, "dry_run": True, "tweets_found": 5, "tweets_seeded": 5},
            ) as mock_seed:
                rc, out = run_cli("seed-from-drive", "--extra-root", "X_Download", "--dry-run")
            self.assertEqual(rc, 0)
            self.assertTrue(out["dry_run"])
            self.assertEqual(out["tweets_seeded"], 5)
            mock_seed.assert_called_once()
            self.assertEqual(mock_seed.call_args.kwargs["extra_roots"], ["X_Download"])

            rc, out = run_cli("box", "wake")
            self.assertEqual(rc, 0)
            self.assertEqual(out["box_status"], "running")

            rc, out = run_cli("box", "status")
            self.assertEqual(rc, 0)
            self.assertEqual(out["db_box_status"], "running")

            rc, out = run_cli("box", "sleep")
            self.assertEqual(rc, 0)
            self.assertEqual(out["box_status"], "sleeping")

            rc, out = run_cli("box", "keepalive", "--force")
            self.assertEqual(rc, 0)
            self.assertTrue(out["ok"])

            rc, out = run_cli("sync-now", "--flush-heavy")
            self.assertEqual(rc, 0)
            self.assertEqual(out["backfills_enqueued"], 1)

            # Re-check retry on a failed task
            tid = store.enqueue_tweet_task("alice", "9001")
            assert tid is not None
            store.fail_task(tid, error_type=ErrorType.NETWORK_ERROR, error_message="net err")
            rc, out = run_cli("retry")
            self.assertEqual(rc, 0)
            self.assertEqual(out["requeued"], 1)

            rc, out = run_cli("flush-heavy")
            self.assertEqual(rc, 0)

            rc, out = run_cli("account", "remove", "alice")
            self.assertEqual(rc, 0)
            self.assertTrue(out["removed"])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
