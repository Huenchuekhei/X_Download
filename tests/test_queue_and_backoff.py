"""Unit tests for error classification, backoff math, SQLite QueueStore, and ProxyRouter."""

from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from xdl.config import AppConfig
from xdl.db import QueueStore, TaskStatus
from xdl.errors import (
    DriveUploadError,
    ErrorType,
    PERMANENT_ERROR_TYPES,
    ProxyNotConfiguredError,
    XdlError,
    classify_download_error,
    classify_drive_error,
    compute_backoff_seconds,
)
from xdl.proxy_router import ProxyRouter
from xdl.redact import GLOBAL_REDACTOR, register_secrets


class ErrorsAndBackoffTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()

    def tearDown(self) -> None:
        GLOBAL_REDACTOR.clear()

    def test_error_taxonomy_and_permanent_flag(self) -> None:
        self.assertIn(ErrorType.NOT_FOUND_404, PERMANENT_ERROR_TYPES)
        err = XdlError(ErrorType.NOT_FOUND_404, "404 Not Found with auth_token=secret_123456")
        self.assertTrue(err.permanent)
        self.assertNotIn("secret_123456", str(err))

    def test_classify_download_error_cases(self) -> None:
        register_secrets("my_secret_cookie_val")

        et, summary, retry_after = classify_download_error(
            "HTTP 429 Too Many Requests; Retry-After: 240; auth_token=my_secret_cookie_val"
        )
        self.assertEqual(et, ErrorType.RATE_LIMIT_429)
        self.assertEqual(retry_after, 240)
        self.assertNotIn("my_secret_cookie_val", summary)

        self.assertEqual(classify_download_error("404 User not found")[0], ErrorType.NOT_FOUND_404)
        self.assertEqual(classify_download_error("NotFoundError: Requested user could not be found")[0], ErrorType.NOT_FOUND_404)
        self.assertEqual(classify_download_error("401 Unauthorized: Could not authenticate")[0], ErrorType.AUTH_COOKIE_EXPIRED)
        self.assertEqual(classify_download_error("authenticated cookies needed to access this timeline")[0], ErrorType.AUTH_COOKIE_EXPIRED)
        self.assertEqual(classify_download_error("403 You are unable to view this Tweet (protected)")[0], ErrorType.PROTECTED_ACCOUNT_BLOCKED)
        self.assertEqual(classify_download_error("AuthorizationError: shishi77466 blocked your account")[0], ErrorType.PROTECTED_ACCOUNT_BLOCKED)
        self.assertEqual(classify_download_error("AbortExtraction: Unable to retrieve Tweets from this timeline")[0], ErrorType.PROTECTED_ACCOUNT_BLOCKED)
        self.assertEqual(classify_download_error("Connection refused", used_proxy=True)[0], ErrorType.PROXY_ERROR)
        self.assertEqual(classify_download_error("407 Proxy Authentication Required")[0], ErrorType.PROXY_ERROR)
        self.assertEqual(classify_download_error("ReadTimeout: HTTPSConnectionPool timed out")[0], ErrorType.NETWORK_TIMEOUT)
        self.assertEqual(classify_download_error("ConnectionResetError: [Errno 104]")[0], ErrorType.NETWORK_ERROR)

    def test_classify_drive_error_cases(self) -> None:
        self.assertEqual(classify_drive_error("googleapi: Error 403: userRateLimitExceeded")[0], ErrorType.DRIVE_RATE_LIMIT)
        self.assertEqual(classify_drive_error("verify_link failed: missing webViewLink")[0], ErrorType.DRIVE_LINK_VERIFY_FAILED)
        self.assertEqual(classify_drive_error("rclone copy failed: 502 Bad Gateway")[0], ErrorType.DRIVE_UPLOAD_ERROR)

    def test_compute_backoff_differentiated_bases_and_retry_after_floor(self) -> None:
        cfg = AppConfig(
            backoff_net_base_sec=30,
            backoff_429_base_sec=120,
            backoff_drive_base_sec=45,
            backoff_max_sec=3600,
        )
        self.assertEqual(compute_backoff_seconds(ErrorType.NETWORK_TIMEOUT, 1, cfg, jitter=False), 30.0)
        self.assertEqual(compute_backoff_seconds(ErrorType.NETWORK_TIMEOUT, 3, cfg, jitter=False), 120.0)
        self.assertEqual(compute_backoff_seconds(ErrorType.RATE_LIMIT_429, 1, cfg, jitter=False), 120.0)
        self.assertEqual(compute_backoff_seconds(ErrorType.RATE_LIMIT_429, 2, cfg, jitter=False), 240.0)
        self.assertEqual(compute_backoff_seconds(ErrorType.DRIVE_UPLOAD_ERROR, 2, cfg, jitter=False), 90.0)
        self.assertEqual(compute_backoff_seconds(ErrorType.RATE_LIMIT_429, 10, cfg, jitter=False), 3600.0)

        # Retry-After floor is respected even with jitter enabled
        for _ in range(20):
            delay = compute_backoff_seconds(
                ErrorType.RATE_LIMIT_429, 1, cfg, retry_after_sec=300, jitter=True
            )
            self.assertGreaterEqual(delay, 300.0)
            self.assertLessEqual(delay, 360.0)

        # Jitter stays within +-20%
        for _ in range(20):
            delay = compute_backoff_seconds(ErrorType.NETWORK_TIMEOUT, 1, cfg, jitter=True)
            self.assertGreaterEqual(delay, 24.0)
            self.assertLessEqual(delay, 36.0)


class QueueStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "queue.sqlite3"
        self.store = QueueStore(self.db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def test_wal_mode_and_completed_tweets_check_constraint(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            self.assertEqual(mode.lower(), "wal")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO completed_tweets (tweet_id, username, drive_primary_url, completed_at)
                    VALUES ('t1', 'alice', '', '2026-12-05T00:00:00Z')
                    """
                )
        finally:
            conn.close()

    def test_account_lifecycle_and_sync_markers(self) -> None:
        acct = self.store.upsert_account("@Alice", display_name="Alice", protected=True)
        self.assertEqual(acct["username"], "alice")
        self.assertEqual(acct["protected"], 1)
        self.assertEqual(acct["backfill_completed"], 0)

        self.store.upsert_account("bob", enabled=False)
        self.assertEqual(len(self.store.list_accounts()), 2)
        self.assertEqual([a["username"] for a in self.store.list_accounts(enabled_only=True)], ["alice"])

        self.store.mark_account_backfill_completed("alice")
        self.store.update_account_sync_marker("alice", last_tweet_id="999001")
        refreshed = self.store.get_account("Alice")
        assert refreshed is not None
        self.assertEqual(refreshed["backfill_completed"], 1)
        self.assertEqual(refreshed["last_tweet_id"], "999001")

    def test_enqueue_claim_strict_complete_and_dedupe(self) -> None:
        tid1 = self.store.enqueue_tweet_task("alice", "1001", tweet_url="https://x.com/alice/status/1001", priority=100)
        tid2 = self.store.enqueue_tweet_task("alice", "1001")  # deduped
        self.assertEqual(tid1, tid2)

        bf1 = self.store.enqueue_backfill_task("alice", priority=50)
        bf2 = self.store.enqueue_backfill_task("alice", priority=50)
        self.assertEqual(bf1, bf2)

        # Backfill has higher priority (50 < 100)
        claimed_bf = self.store.claim_next_light_task(worker_node="sg1")
        assert claimed_bf is not None
        self.assertEqual(claimed_bf["id"], bf1)
        self.assertEqual(claimed_bf["status"], TaskStatus.RUNNING_SG1.value)
        self.store.complete_backfill_task(bf1, last_tweet_id="1001")

        claimed_t1 = self.store.claim_next_light_task(worker_node="sg1")
        assert claimed_t1 is not None
        self.assertEqual(claimed_t1["id"], tid1)
        self.store.mark_task_uploading(tid1)

        # Strict Drive link verification rejects empty URL or incomplete files
        with self.assertRaises(DriveUploadError):
            self.store.complete_tweet_task(
                tid1,
                drive_primary_url="",
                files=[{"file_id": "fid1", "web_view_link": "https://drive.google.com/file/d/fid1/view"}],
            )
        with self.assertRaises(DriveUploadError):
            self.store.complete_tweet_task(
                tid1,
                drive_primary_url="https://drive.google.com/file/d/fid1/view",
                files=[{"file_id": "fid1", "web_view_link": ""}],
            )
        self.assertFalse(self.store.is_tweet_completed("1001"))

        # Valid completion writes ledger and prevents re-enqueueing
        self.store.complete_tweet_task(
            tid1,
            drive_primary_url="https://drive.google.com/file/d/fid1/view",
            files=[{"file_id": "fid1", "web_view_link": "https://drive.google.com/file/d/fid1/view", "size_bytes": 1234}],
        )
        self.assertTrue(self.store.is_tweet_completed("1001"))
        self.assertEqual(self.store.get_completed_tweet_ids("alice"), {"1001"})
        self.assertIsNone(self.store.enqueue_tweet_task("alice", "1001"))

    def test_fail_promote_dead_letter_and_reset(self) -> None:
        tid = self.store.enqueue_tweet_task("alice", "2001", max_retries=1)
        assert tid is not None
        self.store.claim_next_light_task()

        now = time.time()
        status1 = self.store.fail_task(
            tid,
            error_type=ErrorType.RATE_LIMIT_429,
            error_message="429 error with http://user:secretpw@1.2.3.4:10808",
            next_retry_at=now + 60,
        )
        self.assertEqual(status1, TaskStatus.FAILED_RETRYABLE)
        failed = self.store.list_failed_tasks()
        self.assertEqual(len(failed), 1)
        self.assertNotIn("secretpw", failed[0]["last_error"])

        # Not due yet
        self.assertEqual(self.store.promote_due_retries(now=now + 10), 0)
        # Due now
        self.assertEqual(self.store.promote_due_retries(now=now + 61), 1)

        # Second failure exceeds max_retries=1 -> DEAD_LETTER
        self.store.claim_next_light_task()
        status2 = self.store.fail_task(
            tid,
            error_type=ErrorType.NETWORK_ERROR,
            error_message="Connection reset",
        )
        self.assertEqual(status2, TaskStatus.DEAD_LETTER)
        self.assertEqual(self.store.reset_failed_tasks_for_retry([tid]), 1)
        claimed = self.store.claim_next_light_task()
        assert claimed is not None
        self.assertEqual(claimed["retry_count"], 0)

        # Permanent 404 goes straight to DEAD_LETTER
        tid_404 = self.store.enqueue_tweet_task("alice", "2002", max_retries=5)
        assert tid_404 is not None
        status_404 = self.store.fail_task(tid_404, error_type=ErrorType.NOT_FOUND_404, error_message="404 Not Found")
        self.assertEqual(status_404, TaskStatus.DEAD_LETTER)

    def test_heavy_batch_requeue_and_crash_recovery(self) -> None:
        light_id = self.store.enqueue_tweet_task("alice", "3001", is_heavy=False)
        heavy_id = self.store.enqueue_tweet_task(
            "alice", "3002", is_heavy=True, heavy_reason="4k", estimated_bytes=600_000_000
        )
        assert light_id is not None and heavy_id is not None

        # Requeue light task to heavy mid-flight
        self.store.claim_next_light_task()
        self.store.requeue_task_to_heavy(light_id, heavy_reason="size>500MB", estimated_bytes=700_000_000)

        pending_heavy = self.store.get_pending_heavy_tasks()
        self.assertEqual(len(pending_heavy), 2)

        batch_id, batch_tasks = self.store.claim_heavy_batch_for_box(max_count=10, worker_node="box-main")
        self.assertIsNotNone(batch_id)
        self.assertEqual(len(batch_tasks), 2)
        self.assertTrue(all(t["status"] == TaskStatus.DISPATCHED_BOX.value for t in batch_tasks))

        # Simulate crash recovery
        recovered = self.store.recover_interrupted_state()
        self.assertEqual(recovered["requeued_heavy"], 2)
        self.assertEqual(len(self.store.get_pending_heavy_tasks()), 2)

        # Scheduler state & summary
        self.store.set_state("box_last_keepalive_ts", "1700000000")
        self.assertEqual(self.store.get_state("box_last_keepalive_ts"), "1700000000")
        summary = self.store.summary()
        self.assertEqual(summary["total_tasks"], 2)
        self.assertEqual(summary["by_status"][TaskStatus.PENDING_HEAVY.value], 2)

    def test_seed_completed_tweet_strict_validation_and_idempotency(self) -> None:
        files = [
            {
                "filename": "alice_2025-05-01_7001_001.mp4",
                "file_id": "FID_7001",
                "web_view_link": "https://drive.google.com/file/d/FID_7001/view",
                "size_bytes": 4096,
            }
        ]
        inserted = self.store.seed_completed_tweet(
            tweet_id="7001",
            username="@Alice",
            drive_primary_url="https://drive.google.com/file/d/FID_7001/view",
            files=files,
            tweet_created_at="2025-05-01",
        )
        self.assertTrue(inserted)
        self.assertTrue(self.store.is_tweet_completed("7001"))

        # Idempotent second insert returns False and enqueue skips completed tweet
        inserted_again = self.store.seed_completed_tweet(
            tweet_id="7001",
            username="alice",
            drive_primary_url="https://drive.google.com/file/d/FID_7001/view",
            files=files,
        )
        self.assertFalse(inserted_again)
        self.assertIsNone(self.store.enqueue_tweet_task("alice", "7001"))

        # Rejects missing drive link / file_id
        with self.assertRaises(DriveUploadError):
            self.store.seed_completed_tweet(
                tweet_id="7002",
                username="alice",
                drive_primary_url="",
                files=files,
            )


class ProxyRouterTests(unittest.TestCase):
    def test_routing_protected_vs_public_and_drive_env_strip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QueueStore(Path(tmp) / "q.sqlite3")
            try:
                store.upsert_account("db_protected", protected=True)
                cfg = AppConfig(
                    node_role="box",
                    xdl_home=Path(tmp),
                    hk_proxy_enabled=True,
                    hk_proxy_scheme="http",
                    hk_proxy_host="183.87.153.212",
                    hk_proxy_port=10808,
                    hk_proxy_user="u1",
                    hk_proxy_pass="p@ss",
                    protected_accounts={"env_protected"},
                )
                router = ProxyRouter(cfg, store=store)

                self.assertTrue(router.is_protected("@Env_Protected"))
                self.assertTrue(router.is_protected("db_protected"))
                self.assertFalse(router.is_protected("public_user"))

                self.assertIsNone(router.resolve_proxy("public_user"))
                proxy_url = router.resolve_proxy("db_protected")
                self.assertEqual(proxy_url, "http://u1:p%40ss@183.87.153.212:10808")
                self.assertEqual(router.resolve_proxy("public_user", force_proxy=True), proxy_url)
                self.assertIsNone(router.resolve_proxy("env_protected", force_proxy=False))

                # Raises ProxyNotConfiguredError when protected needs proxy on remote node and disabled
                cfg_disabled = AppConfig(
                    node_role="box",
                    xdl_home=Path(tmp),
                    hk_proxy_enabled=False,
                    protected_accounts={"alice"},
                )
                with self.assertRaises(ProxyNotConfiguredError):
                    ProxyRouter(cfg_disabled).resolve_proxy("alice")

                # On Flexus primary, protected accounts go direct locally (no hairpinning)
                cfg_flexus = AppConfig(
                    node_role="flexus",
                    xdl_home=Path(tmp),
                    hk_proxy_enabled=True,
                    hk_proxy_host="183.87.153.212",
                    hk_proxy_port=10808,
                    hk_proxy_user="u1",
                    hk_proxy_pass="p@ss",
                    protected_accounts={"alice"},
                )
                flexus_router = ProxyRouter(cfg_flexus, store=store)
                self.assertTrue(flexus_router.is_protected("alice"))
                self.assertIsNone(flexus_router.resolve_proxy("alice"))

                cleaned = ProxyRouter.drive_env_without_proxy(
                    {
                        "PATH": "/usr/bin",
                        "HTTP_PROXY": "http://proxy:10808",
                        "HTTPS_PROXY": "http://proxy:10808",
                        "ALL_PROXY": "socks5://proxy:10808",
                        "http_proxy": "http://proxy:10808",
                    }
                )
                self.assertEqual(cleaned, {"PATH": "/usr/bin"})
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
