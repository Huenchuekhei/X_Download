"""Comprehensive unit tests for single-tweet parsing, dedup, non-monitoring, routing, and migration."""

from __future__ import annotations

import gc
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import x_downloader as xdl
from xdl.config import AppConfig
from xdl.db import QueueStore, TaskStatus
from xdl.errors import ErrorType
from xdl.scheduler import Scheduler
from xdl.single_tweet import (
    ParsedTweetUrl,
    RESERVED_USERNAMES,
    SINGLE_TWEET_HOSTS,
    get_single_tweet_status,
    map_task_status_to_api,
    map_task_status_to_ui,
    parse_single_tweet_url,
    submit_single_tweet,
)


class _StubDownloader:
    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def download_tweet(self, **kwargs: Any) -> Any:
        return self._handler(**kwargs)

    @staticmethod
    def cleanup_stage_dir(stage_dir: Path) -> None:
        pass


class _StubUploader:
    def upload_and_verify(self, local_files: list[Path], **kwargs: Any) -> list[dict[str, Any]]:
        return []

    def sync_legacy_ledger(self, username: str, tweet_id: str, records: list[Any]) -> int:
        return 0


class SingleTweetParserAndMappingTests(unittest.TestCase):
    def test_valid_url_variants_and_snowflake_decoding(self) -> None:
        tid = "1890000000000000000"
        valid_cases = [
            f"https://x.com/Alice/status/{tid}",
            f"http://twitter.com/Alice/statuses/{tid}",
            f"https://www.x.com/Alice/status/{tid}?s=20&t=abc123",
            f"https://mobile.x.com/Alice/status/{tid}/photo/1",
            f"https://www.twitter.com/Alice/status/{tid}/video/1/",
            f"https://mobile.twitter.com/Alice/status/{tid}/media/1#fragment",
            f"https://x.com/Alice/status/{tid}/analytics?s=46",
            f"https://x.com/Alice/status/{tid}/",
            f"快来看这条推文：https://x.com/Alice/status/{tid}?s=20。",
            f"x.com/Alice/status/{tid}?s=20!",
            f"twitter.com/Alice/statuses/{tid}，",
            f"mobile.x.com/Alice/status/{tid}",
        ]
        for raw in valid_cases:
            with self.subTest(raw=raw):
                parsed = parse_single_tweet_url(raw)
                self.assertIsInstance(parsed, ParsedTweetUrl)
                self.assertEqual(parsed.username, "alice")
                self.assertEqual(parsed.display_username, "Alice")
                self.assertEqual(parsed.tweet_id, tid)
                self.assertEqual(parsed.tweet_url, f"https://x.com/alice/status/{tid}")
                self.assertRegex(parsed.tweet_created_at, r"^\d{4}-\d{2}-\d{2}$")

        # Pre-snowflake numeric tweet ID (5..14 digits) decodes tweet_created_at as ""
        legacy_parsed = parse_single_tweet_url("https://x.com/jack/status/12345")
        self.assertEqual(legacy_parsed.username, "jack")
        self.assertEqual(legacy_parsed.tweet_id, "12345")
        self.assertEqual(legacy_parsed.tweet_created_at, "")

        # Exact 15-char X handle is accepted
        handle15 = "exact_15_chars_"
        self.assertEqual(len(handle15), 15)
        parsed15 = parse_single_tweet_url(f"https://x.com/{handle15}/status/{tid}")
        self.assertEqual(parsed15.username, handle15)

    def test_overlong_username_raises_explicit_value_error(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            parse_single_tweet_url("https://x.com/thisusernameis16c/status/1845678901234567890")
        self.assertIn("15", str(ctx.exception))

    def test_invalid_urls_raise_explicit_value_error(self) -> None:
        invalid_cases = [
            None,
            "",
            "   ",
            "https://x.com/alice",
            "https://x.com/alice/",
            "https://x.com/alice/media",
            "https://twitter.com/alice/likes",
            "x.com/alice",
            "https://x.com/i/status/1890000000000000000",
            "https://x.com/i/web/status/1890000000000000000",
            "https://x.com/alice/status",
            "https://x.com/alice/status/",
            "https://x.com/alice/status/abc",
            "https://x.com/alice/status/1234",
            "https://x.com/alice/status/12345abc",
            f"https://x.com/alice/status/{'1' * 26}",
            "https://x.com/alice/status/1890000000000000000/unknown/seg",
            "https://t.co/abc123",
            "t.co/abc123",
            "https://x.com.evil.com/alice/status/1890000000000000000",
            "x.com.evil.com/alice/status/1890000000000000000",
            "https://foo.x.com/alice/status/1890000000000000000",
            "https://fxtwitter.com/alice/status/1890000000000000000",
            "ftp://x.com/alice/status/1890000000000000000",
            "https://user:pass@x.com/alice/status/1890000000000000000",
            "https://x.com/thisusernameis16c/status/1845678901234567890",
            "@alice",
        ]
        for reserved in sorted(RESERVED_USERNAMES):
            invalid_cases.append(f"https://x.com/{reserved}/status/1890000000000000000")

        for raw in invalid_cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError) as ctx:
                    parse_single_tweet_url(raw)
                self.assertTrue(str(ctx.exception).strip())

        self.assertIn("x.com", SINGLE_TWEET_HOSTS)
        self.assertIn("mobile.twitter.com", SINGLE_TWEET_HOSTS)

    def test_status_mapping_helpers(self) -> None:
        self.assertEqual(map_task_status_to_api(TaskStatus.COMPLETED.value), "stored")
        self.assertEqual(map_task_status_to_api(TaskStatus.PENDING_LIGHT.value), "queued")
        self.assertEqual(map_task_status_to_api(TaskStatus.PENDING_HEAVY.value), "queued")
        self.assertEqual(map_task_status_to_api(TaskStatus.FAILED_RETRYABLE.value), "queued")
        self.assertEqual(map_task_status_to_api(TaskStatus.RUNNING_SG1.value), "downloading")
        self.assertEqual(map_task_status_to_api(TaskStatus.DISPATCHED_BOX.value), "downloading")
        self.assertEqual(map_task_status_to_api(TaskStatus.DISPATCHED_ALTARE.value), "downloading")
        self.assertEqual(map_task_status_to_api(TaskStatus.UPLOADING_SG1.value), "uploading")
        self.assertEqual(map_task_status_to_api(TaskStatus.DEAD_LETTER.value), "failed")
        self.assertEqual(map_task_status_to_api("UNKNOWN_STATUS"), "queued")

        self.assertEqual(map_task_status_to_ui(TaskStatus.PENDING_LIGHT.value), ("waiting", 0))
        self.assertEqual(map_task_status_to_ui(TaskStatus.PENDING_HEAVY.value), ("waiting", 0))
        self.assertEqual(map_task_status_to_ui(TaskStatus.FAILED_RETRYABLE.value), ("waiting", 0))
        self.assertEqual(map_task_status_to_ui(TaskStatus.RUNNING_SG1.value), ("active", 35))
        self.assertEqual(map_task_status_to_ui(TaskStatus.DISPATCHED_BOX.value), ("active", 35))
        self.assertEqual(map_task_status_to_ui(TaskStatus.DISPATCHED_ALTARE.value), ("active", 35))
        self.assertEqual(map_task_status_to_ui(TaskStatus.UPLOADING_SG1.value), ("active", 80))
        self.assertEqual(map_task_status_to_ui(TaskStatus.COMPLETED.value), ("done", 100))
        self.assertEqual(map_task_status_to_ui(TaskStatus.DEAD_LETTER.value), ("failed", 0))


class SingleTweetDedupRoutingAndMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.base = Path(self._tmp.name)
        self.xdl_home = self.base / "xdl_home"
        self.xdl_home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.xdl_home / "queue.sqlite3"
        self.cookies_file = self.xdl_home / "cookies.txt"
        self.cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")

        self._saved_ledger = xdl.LEDGER_FILE
        self._saved_archive = xdl.ARCHIVE_FILE
        self._saved_home = xdl.XDL_HOME
        xdl.XDL_HOME = self.xdl_home
        xdl.ARCHIVE_FILE = self.xdl_home / "archive.sqlite3"
        xdl.LEDGER_FILE = self.xdl_home / "downloads.sqlite3"

        self.store = QueueStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        xdl.LEDGER_FILE = self._saved_ledger
        xdl.ARCHIVE_FILE = self._saved_archive
        xdl.XDL_HOME = self._saved_home
        gc.collect()
        self._tmp.cleanup()

    def _make_cfg(self, **overrides: Any) -> AppConfig:
        params: dict[str, Any] = {
            "xdl_home": self.xdl_home,
            "queue_db_path": self.db_path,
            "temp_dir": self.xdl_home / "tmp",
            "x_cookies_file": str(self.cookies_file),
            "node_role": "flexus",
            "box_enabled": False,
            "altare_enabled": True,
            "disk_min_free_mb": 100,
        }
        params.update(overrides)
        return AppConfig(**params)

    def test_completed_tweets_dedup_hit_returns_200_without_tasks_or_accounts(self) -> None:
        tid = "1891111111111111111"
        drive_url = "https://drive.google.com/file/d/completed123/view"
        self.store.seed_completed_tweet(
            tweet_id=tid,
            username="alice",
            drive_primary_url=drive_url,
            files=[
                {
                    "filename": f"alice_2026-12-17_{tid}_1.mp4",
                    "file_id": "completed123",
                    "web_view_link": drive_url,
                    "size_bytes": 4096,
                }
            ],
        )

        code, res = submit_single_tweet(
            self.store,
            f"https://x.com/Alice/status/{tid}?s=20",
            check_legacy_ledger=False,
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "stored")
        self.assertEqual(res["task_status"], "stored")
        self.assertTrue(res["already_exists"])
        self.assertEqual(res["drive_url"], drive_url)
        self.assertIsNone(res["task_id"])
        self.assertEqual(res["source"], "single")
        self.assertFalse(res["monitored"])
        self.assertEqual(len(res["files"]), 1)

        self.assertEqual(self.store.summary()["total_tasks"], 0)
        self.assertEqual(self.store.list_accounts(), [])

    def test_legacy_ledger_dedup_synced_vs_unsynced_or_empty_url(self) -> None:
        xdl.ensure_download_store()
        synced_tid = "1892222222222222222"
        unsynced_tid = "1893333333333333333"
        empty_url_tid = "1894444444444444444"
        drive_url = "https://drive.google.com/file/d/leg_sync_1/view"

        con = sqlite3.connect(str(xdl.LEDGER_FILE))
        try:
            con.execute(
                """
                INSERT INTO media (
                    key, username, tweet_id, media_index, filename, path, size, downloaded_at,
                    cloud_synced, cloud_file_id, cloud_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"alice/{synced_tid}_1.mp4",
                    "alice",
                    synced_tid,
                    1,
                    f"alice_2026-12-17_{synced_tid}_1.mp4",
                    "/tmp/a.mp4",
                    8192,
                    "2026-12-17 00:00:00",
                    1,
                    "leg_sync_1",
                    drive_url,
                ),
            )
            con.execute(
                """
                INSERT INTO media (
                    key, username, tweet_id, media_index, filename, path, size, downloaded_at,
                    cloud_synced, cloud_file_id, cloud_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"bob/{unsynced_tid}_1.mp4",
                    "bob",
                    unsynced_tid,
                    1,
                    f"bob_2026-12-17_{unsynced_tid}_1.mp4",
                    "/tmp/b.mp4",
                    1024,
                    "2026-12-17 00:00:00",
                    0,
                    "",
                    "https://drive.google.com/file/d/should_ignore/view",
                ),
            )
            con.execute(
                """
                INSERT INTO media (
                    key, username, tweet_id, media_index, filename, path, size, downloaded_at,
                    cloud_synced, cloud_file_id, cloud_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"carol/{empty_url_tid}_1.mp4",
                    "carol",
                    empty_url_tid,
                    1,
                    f"carol_2026-12-17_{empty_url_tid}_1.mp4",
                    "/tmp/c.mp4",
                    1024,
                    "2026-12-17 00:00:00",
                    1,
                    "id_no_url",
                    "",
                ),
            )
            con.commit()
        finally:
            con.close()

        # Synced row hits legacy ledger
        code_hit, res_hit = submit_single_tweet(
            self.store, f"https://x.com/alice/status/{synced_tid}"
        )
        self.assertEqual(code_hit, 200)
        self.assertEqual(res_hit["status"], "stored")
        self.assertTrue(res_hit["already_exists"])
        self.assertEqual(res_hit["drive_url"], drive_url)
        self.assertEqual(res_hit["files"][0]["file_id"], "leg_sync_1")
        self.assertEqual(self.store.summary()["total_tasks"], 0)
        self.assertEqual(self.store.list_accounts(), [])

        status_hit = get_single_tweet_status(self.store, tweet_id=synced_tid)
        self.assertTrue(status_hit["found"])
        self.assertEqual(status_hit["status"], "stored")
        self.assertEqual(status_hit["drive_url"], drive_url)

        # Unsynced or empty cloud_url rows must NOT be treated as stored
        code_unsynced, res_unsynced = submit_single_tweet(
            self.store, f"https://x.com/bob/status/{unsynced_tid}"
        )
        self.assertEqual(code_unsynced, 202)
        self.assertEqual(res_unsynced["status"], "queued")
        self.assertFalse(res_unsynced["already_exists"])

        code_empty, res_empty = submit_single_tweet(
            self.store, f"https://x.com/carol/status/{empty_url_tid}"
        )
        self.assertEqual(code_empty, 202)
        self.assertEqual(res_empty["status"], "queued")
        self.assertFalse(res_empty["already_exists"])

    def test_enqueue_dedupe_and_scheduler_sync_never_probes_or_monitors(self) -> None:
        tid = "1895555555555555555"
        cfg = self._make_cfg()

        code1, res1 = submit_single_tweet(
            self.store,
            f"https://x.com/Solo_Creator/status/{tid}?s=20",
            cfg=cfg,
            media_type="videos",
            max_duration=180,
            check_legacy_ledger=False,
        )
        self.assertEqual(code1, 202)
        self.assertFalse(res1["already_exists"])
        self.assertEqual(res1["status"], "queued")
        self.assertEqual(res1["task_status"], TaskStatus.PENDING_LIGHT.value)
        self.assertEqual(res1["source"], "single")
        self.assertFalse(res1["monitored"])
        task_id = res1["task_id"]
        self.assertIsInstance(task_id, int)

        # Repeat submission (twitter.com variant) dedupes onto same task_id
        code2, res2 = submit_single_tweet(
            self.store,
            f"https://mobile.twitter.com/solo_creator/statuses/{tid}/video/1",
            cfg=cfg,
            check_legacy_ledger=False,
        )
        self.assertEqual(code2, 200)
        self.assertTrue(res2["already_exists"])
        self.assertEqual(res2["task_id"], task_id)
        self.assertEqual(res2["status"], "queued")

        rows = self.store.list_single_tweet_tasks()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["task_kind"], "tweet")
        self.assertEqual(row["source"], "single")
        self.assertEqual(row["dedupe_key"], f"tweet:{tid}")
        self.assertEqual(row["payload"]["media_type"], "videos")
        self.assertEqual(row["payload"]["max_duration"], 180)
        self.assertFalse(row["payload"]["monitored"])

        # Zero accounts rows created
        self.assertEqual(self.store.list_accounts(), [])

        # Scheduler incremental sync must perform 0 probes and 0 backfills for solo_creator
        probe_calls: list[str] = []

        def fake_probe(username: str, *_args: Any, **_kwargs: Any) -> list[Any]:
            probe_calls.append(username)
            return []

        sched = Scheduler(cfg, store=self.store, probe_fn=fake_probe)
        sync_res = sched.run_incremental_sync()
        self.assertEqual(probe_calls, [])
        self.assertEqual(sync_res["accounts_synced"], 0)
        self.assertEqual(sync_res["backfills_enqueued"], 0)
        self.assertEqual(self.store.list_accounts(), [])

    def test_heavy_classification_and_status_queries(self) -> None:
        cfg = self._make_cfg(heavy_size_mb_threshold=50)
        tid = "1896666666666666666"

        # Before submit: not_found
        st_missing = get_single_tweet_status(
            self.store,
            raw_url=f"https://x.com/heavy_user/status/{tid}",
            check_legacy_ledger=False,
        )
        self.assertFalse(st_missing["found"])
        self.assertEqual(st_missing["status"], "not_found")
        self.assertIsNone(st_missing["task_id"])

        code, res = submit_single_tweet(
            self.store,
            f"https://x.com/heavy_user/status/{tid}",
            cfg=cfg,
            estimated_bytes=120 * 1024 * 1024,
            is_4k=True,
            check_legacy_ledger=False,
        )
        self.assertEqual(code, 202)
        self.assertEqual(res["task_status"], TaskStatus.PENDING_HEAVY.value)

        st_queued = get_single_tweet_status(self.store, tweet_id=tid, check_legacy_ledger=False)
        self.assertTrue(st_queued["found"])
        self.assertEqual(st_queued["status"], "queued")
        self.assertEqual(st_queued["task_status"], TaskStatus.PENDING_HEAVY.value)
        self.assertEqual(st_queued["task_id"], res["task_id"])

        # Mismatched tweet_id vs raw_url raises ValueError
        with self.assertRaises(ValueError):
            get_single_tweet_status(
                self.store,
                tweet_id="9999999999999999999",
                raw_url=f"https://x.com/heavy_user/status/{tid}",
                check_legacy_ledger=False,
            )

        # Transition through uploading -> completed and verify live status
        self.store.mark_task_uploading(res["task_id"])
        st_up = get_single_tweet_status(self.store, tweet_id=tid, check_legacy_ledger=False)
        self.assertEqual(st_up["status"], "uploading")
        self.assertEqual(st_up["task_status"], TaskStatus.UPLOADING_SG1.value)

        drive_url = "https://drive.google.com/file/d/heavy_done/view"
        self.store.complete_tweet_task(
            res["task_id"],
            drive_primary_url=drive_url,
            files=[
                {
                    "filename": f"heavy_user_2026-12-17_{tid}_1.mp4",
                    "file_id": "heavy_done",
                    "web_view_link": drive_url,
                    "size_bytes": 120 * 1024 * 1024,
                }
            ],
            completed_by="flexus",
        )
        st_done = get_single_tweet_status(self.store, tweet_id=tid, check_legacy_ledger=False)
        self.assertEqual(st_done["status"], "stored")
        self.assertEqual(st_done["task_status"], TaskStatus.COMPLETED.value)
        self.assertEqual(st_done["drive_url"], drive_url)
        self.assertEqual(len(st_done["files"]), 1)

    def test_routing_stickiness_guard_protected_accounts_and_existing_monitored(self) -> None:
        # 1. Unmonitored light single tweet claimed by Flexus without inserting accounts
        res_light = self.store.enqueue_single_tweet_task("unmonitored_a", "1897000000000000001")
        self.assertEqual(res_light["action"], "enqueued")
        claimed_flexus = self.store.claim_next_light_task(
            worker_node="flexus",
            include_backfill=False,
            exclude_altare_pinned=True,
            protected_accounts=set(),
            lease_sec=300.0,
        )
        assert claimed_flexus is not None
        self.assertEqual(claimed_flexus["id"], res_light["task"]["id"])
        self.assertIsNone(self.store.get_account("unmonitored_a"))

        # 2. Unmonitored heavy single tweet claimed by Altare without inserting accounts
        res_heavy = self.store.enqueue_single_tweet_task(
            "unmonitored_b", "1897000000000000002", is_heavy=True
        )
        bid, claimed_altare, _skipped = self.store.claim_batch_for_altare(
            protected_accounts=set(),
            include_light_overflow=True,
        )
        self.assertIsNotNone(bid)
        self.assertEqual([t["id"] for t in claimed_altare], [res_heavy["task"]["id"]])
        self.assertIsNone(self.store.get_account("unmonitored_b"))

        # 3. Protected account single tweet: skipped by Altare (no account row created), claimed by Flexus
        res_prot = self.store.enqueue_single_tweet_task(
            "prot_creator", "1897000000000000003", is_heavy=True
        )
        bid_prot, claimed_prot_altare, _ = self.store.claim_batch_for_altare(
            protected_accounts={"prot_creator"},
            include_light_overflow=True,
        )
        self.assertIsNone(bid_prot)
        self.assertEqual(claimed_prot_altare, [])
        self.assertIsNone(self.store.get_account("prot_creator"))

        claimed_prot_flexus = self.store.claim_next_light_task(
            worker_node="flexus",
            include_backfill=False,
            exclude_altare_pinned=True,
            protected_accounts={"prot_creator"},
            allow_flexus_only_heavy=True,
        )
        assert claimed_prot_flexus is not None
        self.assertEqual(claimed_prot_flexus["id"], res_prot["task"]["id"])
        self.assertIsNone(self.store.get_account("prot_creator"))

        # 4. Already-monitored creator preserves existing accounts row and pinned_node
        self.store.upsert_account("monitored_altare", enabled=True)
        self.store.mark_account_backfill_completed("monitored_altare", True)
        self.store.pin_account_node("monitored_altare", "altare", only_if_unpinned=False)

        res_mon = self.store.enqueue_single_tweet_task("monitored_altare", "1897000000000000004")
        # Flexus respects existing altare pin and skips it
        skipped_by_flexus = self.store.claim_next_light_task(
            worker_node="flexus",
            include_backfill=False,
            exclude_altare_pinned=True,
        )
        self.assertIsNone(skipped_by_flexus)

        # Altare claims it and preserves the existing monitored account intact
        bid_mon, claimed_mon, _ = self.store.claim_batch_for_altare(include_light_overflow=False)
        self.assertIsNotNone(bid_mon)
        self.assertEqual([t["id"] for t in claimed_mon], [res_mon["task"]["id"]])
        acct_after = self.store.get_account("monitored_altare")
        assert acct_after is not None
        self.assertEqual(acct_after["pinned_node"], "altare")
        self.assertEqual(acct_after["backfill_completed"], 1)

        # 5. Monitored creator pinned to flexus keeps pin intact and is skipped by Altare
        self.store.upsert_account("monitored_flexus", enabled=True)
        self.store.mark_account_backfill_completed("monitored_flexus", True)
        self.store.pin_account_node("monitored_flexus", "flexus", only_if_unpinned=False)
        res_flex_mon = self.store.enqueue_single_tweet_task(
            "monitored_flexus", "1897000000000000005", is_heavy=True
        )
        bid_skip, claimed_skip, _ = self.store.claim_batch_for_altare(include_light_overflow=True)
        self.assertIsNone(bid_skip)
        self.assertEqual(claimed_skip, [])
        claimed_flex_mon = self.store.claim_next_light_task(
            worker_node="flexus",
            include_backfill=False,
            exclude_altare_pinned=True,
            allow_flexus_only_heavy=True,
        )
        assert claimed_flex_mon is not None
        self.assertEqual(claimed_flex_mon["id"], res_flex_mon["task"]["id"])
        acct_flex_after = self.store.get_account("monitored_flexus")
        assert acct_flex_after is not None
        self.assertEqual(acct_flex_after["pinned_node"], "flexus")
        self.assertEqual(acct_flex_after["backfill_completed"], 1)

    def test_single_tweet_failures_preserve_error_classification_without_accounts(self) -> None:
        cfg = self._make_cfg(
            protected_accounts={"prot_fail"},
            max_retries=2,
            hk_proxy_local_direct=True,
        )
        # Case A: protected_account_blocked (403) -> FAILED_RETRYABLE
        # Case B: not_found_404 -> DEAD_LETTER immediately
        # Case C: disk_low (ENOSPC) -> FAILED_RETRYABLE
        t_prot = self.store.enqueue_single_tweet_task("prot_fail", "1898000000000000001")["task"]
        t_404 = self.store.enqueue_single_tweet_task("ghost_user", "1898000000000000002")["task"]
        t_disk = self.store.enqueue_single_tweet_task("disk_user", "1898000000000000003")["task"]

        def dl_handler(*, tweet_id: str, **_kwargs: Any) -> Any:
            if tweet_id == "1898000000000000001":
                raise RuntimeError("403 Forbidden: You are unable to view this Tweet (protected)")
            if tweet_id == "1898000000000000002":
                raise RuntimeError("HTTP 404 NotFoundError: No status found")
            raise OSError(28, "No space left on device")

        sched = Scheduler(
            cfg,
            store=self.store,
            downloader=_StubDownloader(dl_handler),
            uploader=_StubUploader(),
        )
        sched._run_one_light_task(t_prot, now_ts=1_700_000_000.0, cookies_file=self.cookies_file)
        sched._run_one_light_task(t_404, now_ts=1_700_000_000.0, cookies_file=self.cookies_file)
        sched._run_one_light_task(t_disk, now_ts=1_700_000_000.0, cookies_file=self.cookies_file)

        st_prot = self.store.get_tweet_task_by_tweet_id("1898000000000000001")
        st_404 = self.store.get_tweet_task_by_tweet_id("1898000000000000002")
        st_disk = self.store.get_tweet_task_by_tweet_id("1898000000000000003")
        assert st_prot is not None and st_404 is not None and st_disk is not None

        self.assertEqual(st_prot["last_error_type"], ErrorType.PROTECTED_ACCOUNT_BLOCKED.value)
        self.assertEqual(st_prot["status"], TaskStatus.FAILED_RETRYABLE.value)

        self.assertEqual(st_404["last_error_type"], ErrorType.NOT_FOUND_404.value)
        self.assertEqual(st_404["status"], TaskStatus.DEAD_LETTER.value)

        self.assertEqual(st_disk["last_error_type"], ErrorType.DISK_LOW.value)
        self.assertEqual(st_disk["status"], TaskStatus.FAILED_RETRYABLE.value)

        # Single-tweet failures must still keep accounts table clean
        self.assertEqual(self.store.list_accounts(), [])

    def test_legacy_schema_migration_missing_tasks_source_is_idempotent(self) -> None:
        legacy_path = self.base / "legacy_no_source.sqlite3"
        conn = sqlite3.connect(str(legacy_path))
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
                    pinned_node TEXT NOT NULL DEFAULT '',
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
                    lease_until REAL,
                    heartbeat_at REAL,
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
                INSERT INTO tasks (task_kind, dedupe_key, username, tweet_id, status, created_at, updated_at)
                VALUES ('tweet', 'tweet:1001', 'mon_user', '1001', 'PENDING_LIGHT', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                """
            )
            conn.commit()
        finally:
            conn.close()

        for _ in range(3):
            st = QueueStore(legacy_path)
            try:
                cols = {r["name"] for r in st._conn.execute("PRAGMA table_info(tasks)").fetchall()}
                self.assertIn("source", cols)
                idx_names = {
                    r["name"]
                    for r in st._conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
                }
                self.assertIn("idx_tasks_source_id", idx_names)

                legacy_task = st.get_tweet_task_by_tweet_id("1001")
                assert legacy_task is not None
                self.assertEqual(legacy_task["source"], "monitor")
            finally:
                st.close()

        st = QueueStore(legacy_path)
        try:
            code, res = submit_single_tweet(
                st,
                "https://x.com/oneoff/status/1899000000000000001",
                check_legacy_ledger=False,
            )
            self.assertEqual(code, 202)
            single_items = st.list_single_tweet_tasks()
            self.assertEqual([item["tweet_id"] for item in single_items], ["1899000000000000001"])
            self.assertEqual(single_items[0]["id"], res["task_id"])
            self.assertEqual(st.list_accounts(), [])
        finally:
            st.close()


if __name__ == "__main__":
    unittest.main()
