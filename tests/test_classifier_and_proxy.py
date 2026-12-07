"""Unit tests for incremental probe, 4K/size/count/backfill classifier, ProxyRouter, and TweetDownloader."""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from xdl.classifier import ClassificationResult, classify_batch
from xdl.config import AppConfig
from xdl.db import QueueStore
from xdl.downloader import TweetDownloader, check_disk_headroom, sweep_orphan_temp_dirs
from xdl.errors import DownloadError, ErrorType, ProxyNotConfiguredError
from xdl.probe import (
    ProbedMedia,
    ProbedTweet,
    detect_is_4k,
    estimate_media_bytes,
    probe_account_incremental,
)
from xdl.proxy_router import ProxyRouter
from xdl.redact import GLOBAL_REDACTOR


def _make_probed_tweet(
    tweet_id: str,
    *,
    estimated_bytes: int = 1024,
    is_4k: bool = False,
    width: int = 1280,
    height: int = 720,
) -> ProbedTweet:
    return ProbedTweet(
        tweet_id=tweet_id,
        username="alice",
        tweet_url=f"https://x.com/alice/status/{tweet_id}",
        tweet_date="2026-11-30",
        media=[
            ProbedMedia(
                tweet_id=tweet_id,
                username="alice",
                media_index=1,
                media_type="video" if is_4k else "photo",
                tweet_date="2026-11-30",
                width=width,
                height=height,
                duration_sec=10.0 if is_4k else 0.0,
                bitrate=0,
                estimated_bytes=estimated_bytes,
                is_4k=is_4k,
                url=f"https://pbs.twimg.com/media/{tweet_id}.jpg",
            )
        ],
        estimated_bytes=estimated_bytes,
        is_4k=is_4k,
        max_width=width,
        max_height=height,
    )


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.cfg = AppConfig(
            xdl_home=self.base / "xdl_home",
            temp_dir=self.base / "tmp",
            stop_after_skips=3,
        )

    def tearDown(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp.cleanup()

    def test_detect_is_4k_dimensions_and_url_segments(self) -> None:
        self.assertTrue(detect_is_4k(3840, 2160))
        self.assertTrue(detect_is_4k(2160, 3840))
        self.assertTrue(detect_is_4k(4096, 2160))
        self.assertFalse(detect_is_4k(1920, 1080))
        self.assertFalse(detect_is_4k(2560, 1440))

        self.assertTrue(
            detect_is_4k(0, 0, "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/3840x2160/v.mp4")
        )
        self.assertTrue(
            detect_is_4k(0, 0, "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/2160x3840/v.mp4")
        )
        self.assertTrue(
            detect_is_4k(0, 0, "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/4096x2160/v.mp4")
        )
        self.assertFalse(
            detect_is_4k(0, 0, "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/1280x720/v.mp4")
        )

    def test_estimate_media_bytes_preferences_and_video_head_fallback(self) -> None:
        # Bitrate * duration / 8
        self.assertEqual(
            estimate_media_bytes({"bitrate": 8_000_000, "duration": 12.5}),
            12_500_000,
        )
        # Filesize when no bitrate/duration
        self.assertEqual(estimate_media_bytes({"filesize": 4_567_890}), 4_567_890)

        # HEAD fallback is called for videos when bitrate/filesize missing
        head_calls: list[str] = []

        def fake_head(u: str) -> int:
            head_calls.append(u)
            return 9_876_543

        self.assertEqual(
            estimate_media_bytes(
                {"type": "video"},
                "https://video.twimg.com/ext_tw_video/1/pu/vid/1280x720/a.mp4",
                head_fn=fake_head,
            ),
            9_876_543,
        )
        self.assertEqual(len(head_calls), 1)

        # HEAD fallback is NOT called for photos
        self.assertEqual(
            estimate_media_bytes(
                {"type": "photo"},
                "https://pbs.twimg.com/media/abc.jpg",
                head_fn=fake_head,
            ),
            0,
        )
        self.assertEqual(len(head_calls), 1)

    def test_probe_incremental_config_security_and_stop_after_skips(self) -> None:
        cookies_path = self.base / "cookies.txt"
        cookies_path.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
        proxy_url = "http://hkuser:supersecretpass@183.87.153.212:10808"

        captured_cmds: list[list[str]] = []
        captured_configs: list[dict] = []
        captured_modes: list[int] = []

        dump_payload = [
            # New tweet 1001 with 2 items (including a 4K video)
            [
                3,
                "https://pbs.twimg.com/media/1001_1.jpg",
                {
                    "tweet_id": "1001",
                    "date": "2026-12-01 10:00:00",
                    "num": 1,
                    "type": "photo",
                    "width": 1200,
                    "height": 800,
                    "filesize": 200_000,
                },
            ],
            [
                3,
                "https://video.twimg.com/ext_tw_video/1001/pu/vid/avc1/3840x2160/clip.mp4",
                {
                    "tweet_id": "1001",
                    "date": "2026-12-01 10:00:00",
                    "num": 2,
                    "type": "video",
                    "width": 3840,
                    "height": 2160,
                    "bitrate": 16_000_000,
                    "duration": 10.0,
                },
            ],
            # Completed tweet 1000 (skip 1) -> streak breaks at 999
            [3, "https://pbs.twimg.com/media/1000.jpg", {"tweet_id": "1000", "date": "2026-11-30"}],
            # New tweet 999 -> resets skip streak
            [
                3,
                "https://pbs.twimg.com/media/999.jpg",
                {"tweet_id": "999", "date": "2026-11-29", "filesize": 50_000},
            ],
            # 3 consecutive completed tweets -> triggers stop_after_skips=3
            [3, "https://pbs.twimg.com/media/998.jpg", {"tweet_id": "998", "date": "2026-11-28"}],
            [3, "https://pbs.twimg.com/media/997.jpg", {"tweet_id": "997", "date": "2026-11-27"}],
            [3, "https://pbs.twimg.com/media/996.jpg", {"tweet_id": "996", "date": "2026-11-26"}],
            # Older uncompleted tweet 995 after 3 consecutive skips MUST NOT be emitted
            [
                3,
                "https://pbs.twimg.com/media/995.jpg",
                {"tweet_id": "995", "date": "2026-11-25", "filesize": 10_000},
            ],
        ]

        def fake_runner(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            cfg_idx = cmd.index("--config") + 1
            cfg_file = Path(cmd[cfg_idx])
            captured_configs.append(json.loads(cfg_file.read_text(encoding="utf-8")))
            captured_modes.append(stat.S_IMODE(cfg_file.stat().st_mode))
            return SimpleNamespace(returncode=0, stdout=json.dumps(dump_payload), stderr="")

        tweets = probe_account_incremental(
            "@Alice",
            self.cfg,
            completed_tweet_ids={"1000", "998", "997", "996"},
            proxy_url=proxy_url,
            cookies_file=cookies_path,
            limit=50,
            runner=fake_runner,
        )

        self.assertEqual(len(captured_cmds), 1)
        cmd = captured_cmds[0]
        self.assertIn("--dump-json", cmd)
        self.assertNotIn("--proxy", cmd)
        self.assertNotIn("supersecretpass", " ".join(cmd))
        self.assertEqual(cmd[cmd.index("--range") + 1], "1-50")

        gdl_cfg = captured_configs[0]
        self.assertEqual(gdl_cfg["extractor"]["proxy"], proxy_url)
        self.assertEqual(gdl_cfg["downloader"]["proxy"], proxy_url)
        self.assertEqual(gdl_cfg["extractor"]["twitter"]["cookies"], str(cookies_path))
        self.assertNotIn("archive", gdl_cfg)
        if os.name != "nt":
            self.assertEqual(captured_modes[0], 0o600)

        # Temp config must be cleaned up
        self.assertEqual(list(self.cfg.temp_dir.glob(".gdl_probe_*.json")), [])

        self.assertEqual([t.tweet_id for t in tweets], ["1001", "999"])
        self.assertTrue(tweets[0].is_4k)
        self.assertEqual(tweets[0].max_width, 3840)
        self.assertEqual(tweets[0].max_height, 2160)
        self.assertEqual(tweets[0].estimated_bytes, 200_000 + 20_000_000)
        self.assertFalse(tweets[1].is_4k)
        self.assertEqual(tweets[1].estimated_bytes, 50_000)

    def test_probe_classifies_errors_and_redacts_proxy_password(self) -> None:
        proxy_url = "http://hkuser:secret_proxy_pw_99@183.87.153.212:10808"

        def failing_runner(cmd, **kwargs):
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=f"ProxyError: connection refused via {proxy_url}",
            )

        with self.assertRaises(DownloadError) as ctx:
            probe_account_incremental(
                "alice",
                self.cfg,
                completed_tweet_ids=set(),
                proxy_url=proxy_url,
                runner=failing_runner,
            )

        self.assertEqual(ctx.exception.error_type, ErrorType.PROXY_ERROR)
        self.assertNotIn("secret_proxy_pw_99", str(ctx.exception))

    def test_probe_follows_queue_stubs_from_root_url_and_deduplicates(self) -> None:
        captured_cmds: list[list[str]] = []
        captured_configs: list[dict] = []

        root_payload = [
            [6, "https://x.com/alice/tweets", {"category": "twitter", "subcategory": "user"}],
            [6, "https://x.com/alice/with_replies", {"category": "twitter", "subcategory": "user"}],
            [6, "https://x.com/alice/", {}],
            [6, "https://evil.example.com/x", {}],
        ]
        tweets_payload = [
            [2, {"tweet_id": 2002, "url": "https://bio.example.com"}],
            [
                3,
                "https://pbs.twimg.com/media/2002.jpg",
                {
                    "tweet_id": 2002,
                    "date": "2026-12-02 01:00:00",
                    "num": 1,
                    "type": "photo",
                    "filesize": 1000,
                },
            ],
            [3, "https://pbs.twimg.com/media/2001.jpg", {"tweet_id": 2001, "date": "2026-12-01"}],
            [3, "https://pbs.twimg.com/media/2000.jpg", {"tweet_id": 2000, "date": "2026-11-30"}],
            [3, "https://pbs.twimg.com/media/1999.jpg", {"tweet_id": 1999, "date": "2026-11-29"}],
            [
                3,
                "https://pbs.twimg.com/media/1998.jpg",
                {"tweet_id": 1998, "date": "2026-11-28", "filesize": 500},
            ],
        ]
        replies_payload = [
            [
                3,
                "https://pbs.twimg.com/media/2002.jpg",
                {
                    "tweet_id": 2002,
                    "date": "2026-12-02 01:00:00",
                    "num": 1,
                    "type": "photo",
                    "filesize": 1000,
                },
            ],
            [
                3,
                "https://pbs.twimg.com/media/2003.jpg",
                {
                    "tweet_id": 2003,
                    "date": "2026-12-02 02:00:00",
                    "num": 1,
                    "type": "photo",
                    "filesize": 2000,
                },
            ],
            [3, "https://pbs.twimg.com/media/2001.jpg", {"tweet_id": 2001, "date": "2026-12-01"}],
            [3, "https://pbs.twimg.com/media/2000.jpg", {"tweet_id": 2000, "date": "2026-11-30"}],
            [3, "https://pbs.twimg.com/media/1999.jpg", {"tweet_id": 1999, "date": "2026-11-29"}],
        ]

        def fake_runner(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            cfg_idx = cmd.index("--config") + 1
            cfg_file = Path(cmd[cfg_idx])
            captured_configs.append(json.loads(cfg_file.read_text(encoding="utf-8")))
            target = cmd[-1]
            if target == "https://x.com/alice":
                return SimpleNamespace(returncode=0, stdout=json.dumps(root_payload), stderr="")
            if target == "https://x.com/alice/tweets":
                return SimpleNamespace(returncode=0, stdout=json.dumps(tweets_payload), stderr="")
            if target == "https://x.com/alice/with_replies":
                return SimpleNamespace(returncode=0, stdout=json.dumps(replies_payload), stderr="")
            raise AssertionError(f"Unexpected target URL: {target}")

        tweets = probe_account_incremental(
            "@alice",
            self.cfg,
            completed_tweet_ids={"2001", "2000", "1999"},
            runner=fake_runner,
        )

        self.assertEqual(
            [cmd[-1] for cmd in captured_cmds],
            [
                "https://x.com/alice",
                "https://x.com/alice/tweets",
                "https://x.com/alice/with_replies",
            ],
        )
        self.assertEqual(captured_configs[0]["extractor"]["twitter"]["include"], ["tweets"])
        self.assertEqual(list(self.cfg.temp_dir.glob(".gdl_probe_*.json")), [])

        self.assertEqual([t.tweet_id for t in tweets], ["2002", "2003"])
        self.assertEqual(len(tweets[0].media), 1)
        self.assertEqual(tweets[0].estimated_bytes, 1000)
        self.assertEqual(tweets[1].estimated_bytes, 2000)

    def test_probe_parses_normal_gallery_dl_directory_and_url_entries(self) -> None:
        captured_cmds: list[list[str]] = []
        dump_payload = [
            [
                2,
                {
                    "id": 999999,
                    "url": "https://bio.example.com/should_not_be_media",
                    "author": {"name": "alice"},
                },
            ],
            [
                3,
                "https://pbs.twimg.com/media/3002_1.jpg?format=jpg&name=orig",
                {
                    "tweet_id": 3002,
                    "author": {"name": "alice"},
                    "date": "2026-12-03 08:00:00",
                    "num": 1,
                    "type": "photo",
                    "width": 1600,
                    "height": 900,
                    "filesize": 120_000,
                },
            ],
            [
                3,
                "https://video.twimg.com/ext_tw_video/3002/pu/vid/avc1/3840x2160/vid.mp4",
                {
                    "tweet_id": 3002,
                    "author": {"name": "alice"},
                    "date": "2026-12-03 08:00:00",
                    "num": 2,
                    "type": "video",
                    "width": 3840,
                    "height": 2160,
                    "bitrate": 8_000_000,
                    "duration": 5.0,
                },
            ],
            [
                3,
                "https://pbs.twimg.com/media/3001.jpg",
                {
                    "tweet_id": 3001,
                    "author": {"name": "alice"},
                    "date": "2026-12-02 08:00:00",
                    "num": 1,
                    "type": "photo",
                    "filesize": 50_000,
                },
            ],
        ]

        def fake_runner(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout=json.dumps(dump_payload), stderr="")

        tweets = probe_account_incremental(
            "alice",
            self.cfg,
            completed_tweet_ids={"3001"},
            runner=fake_runner,
        )

        self.assertEqual(len(captured_cmds), 1)
        self.assertEqual([t.tweet_id for t in tweets], ["3002"])
        self.assertEqual(tweets[0].username, "alice")
        self.assertEqual(tweets[0].tweet_url, "https://x.com/alice/status/3002")
        self.assertEqual(tweets[0].tweet_date, "2026-12-03 08:00:00")
        self.assertEqual(len(tweets[0].media), 2)
        self.assertEqual(tweets[0].estimated_bytes, 120_000 + 5_000_000)
        self.assertTrue(tweets[0].is_4k)
        self.assertEqual(tweets[0].max_width, 3840)
        self.assertEqual(tweets[0].max_height, 2160)

    def test_probe_protected_account_classifies_error_instead_of_returning_zero(self) -> None:
        # Case A: Queue -> DataJob exit-0 AuthorizationError payload
        def runner_protected_datajob(cmd, **kwargs):
            if cmd[-1] == "https://x.com/shishi77466":
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([[6, "https://x.com/shishi77466/tweets", {"category": "twitter"}]]),
                    stderr="",
                )
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    [[-1, {"error": "AuthorizationError", "message": "shishi77466's Tweets are protected"}]]
                ),
                stderr="",
            )

        with self.assertRaises(DownloadError) as ctx_a:
            probe_account_incremental(
                "shishi77466",
                self.cfg,
                completed_tweet_ids=set(),
                runner=runner_protected_datajob,
            )
        self.assertEqual(ctx_a.exception.error_type, ErrorType.PROTECTED_ACCOUNT_BLOCKED)

        # Case B: DataJob exit-0 AbortExtraction timeline retrieval blocked
        def runner_timeline_blocked(cmd, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    [[-1, {"error": "AbortExtraction", "message": "Unable to retrieve Tweets from this timeline"}]]
                ),
                stderr="",
            )

        with self.assertRaises(DownloadError) as ctx_b:
            probe_account_incremental(
                "shishi77466",
                self.cfg,
                completed_tweet_ids=set(),
                runner=runner_timeline_blocked,
            )
        self.assertEqual(ctx_b.exception.error_type, ErrorType.PROTECTED_ACCOUNT_BLOCKED)

        # Case C: Non-zero exit with stderr AuthorizationError
        def runner_nonzero_stderr(cmd, **kwargs):
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="[twitter][error] AuthorizationError: shishi77466's Tweets are protected",
            )

        with self.assertRaises(DownloadError) as ctx_c:
            probe_account_incremental(
                "shishi77466",
                self.cfg,
                completed_tweet_ids=set(),
                runner=runner_nonzero_stderr,
            )
        self.assertEqual(ctx_c.exception.error_type, ErrorType.PROTECTED_ACCOUNT_BLOCKED)

        # Case D: DataJob exit-0 rate limit 429 with Retry-After
        def runner_rate_limit_datajob(cmd, **kwargs):
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps(
                    [[-1, {"error": "AbortExtraction", "message": "429 Too Many Requests; Retry-After: 180"}]]
                ),
                stderr="",
            )

        with self.assertRaises(DownloadError) as ctx_d:
            probe_account_incremental(
                "shishi77466",
                self.cfg,
                completed_tweet_ids=set(),
                runner=runner_rate_limit_datajob,
            )
        self.assertEqual(ctx_d.exception.error_type, ErrorType.RATE_LIMIT_429)
        self.assertEqual(ctx_d.exception.retry_after_sec, 180)


class ClassifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = AppConfig(
            heavy_count_threshold=20,
            heavy_size_mb_threshold=500,
        )

    def test_light_batch(self) -> None:
        tweets = [_make_probed_tweet(str(i), estimated_bytes=10 * 1024 * 1024) for i in range(19)]
        res = classify_batch(tweets, self.cfg, is_new_account_backfill=False)
        self.assertIsInstance(res, ClassificationResult)
        self.assertEqual(res.tier, "light")
        self.assertEqual(res.reasons, [])
        self.assertEqual(res.total_tweets, 19)
        self.assertEqual(res.total_bytes, 19 * 10 * 1024 * 1024)
        self.assertFalse(res.has_4k)

    def test_heavy_trigger_new_account_backfill(self) -> None:
        res = classify_batch([_make_probed_tweet("1")], self.cfg, is_new_account_backfill=True)
        self.assertEqual(res.tier, "heavy")
        self.assertIn("new_account_backfill", res.reasons)

    def test_heavy_trigger_tweet_count_threshold(self) -> None:
        tweets = [_make_probed_tweet(str(i), estimated_bytes=1024) for i in range(20)]
        res = classify_batch(tweets, self.cfg)
        self.assertEqual(res.tier, "heavy")
        self.assertIn("tweet_count>=20", res.reasons)

    def test_heavy_trigger_size_threshold(self) -> None:
        exact_500mb = 500 * 1024 * 1024
        res_light = classify_batch([_make_probed_tweet("1", estimated_bytes=exact_500mb)], self.cfg)
        self.assertEqual(res_light.tier, "light")

        res_heavy = classify_batch([_make_probed_tweet("1", estimated_bytes=exact_500mb + 1)], self.cfg)
        self.assertEqual(res_heavy.tier, "heavy")
        self.assertIn("size>500MB", res_heavy.reasons)

    def test_heavy_trigger_contains_4k(self) -> None:
        tweets = [_make_probed_tweet("1", estimated_bytes=5_000_000, is_4k=True, width=3840, height=2160)]
        res = classify_batch(tweets, self.cfg)
        self.assertEqual(res.tier, "heavy")
        self.assertTrue(res.has_4k)
        self.assertIn("contains_4k", res.reasons)


class ProxyAndDownloaderTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.cfg = AppConfig(
            node_role="box",
            xdl_home=self.base / "xdl_home",
            temp_dir=self.base / "tmp",
            disk_min_free_mb=1,
            hk_proxy_enabled=True,
            hk_proxy_scheme="http",
            hk_proxy_host="183.87.153.212",
            hk_proxy_port=10808,
            hk_proxy_user="u1",
            hk_proxy_pass="p1_secret",
            protected_accounts={"secret_vip"},
        )
        self.store = QueueStore(self.cfg.queue_db_path)

    def tearDown(self) -> None:
        self.store.close()
        GLOBAL_REDACTOR.clear()
        self._tmp.cleanup()

    def test_proxy_router_hk_vs_direct_and_drive_env_strip(self) -> None:
        self.store.upsert_account("db_protected", protected=True)
        router = ProxyRouter(self.cfg, self.store)

        self.assertIsNone(router.resolve_proxy("public_user"))
        self.assertEqual(
            router.resolve_proxy("@Secret_VIP"),
            "http://u1:p1_secret@183.87.153.212:10808",
        )
        self.assertEqual(
            router.resolve_proxy("db_protected"),
            "http://u1:p1_secret@183.87.153.212:10808",
        )

        # Disabled proxy for protected account on remote node must raise ProxyNotConfiguredError
        disabled_cfg = AppConfig(
            node_role="box",
            xdl_home=self.base / "xdl2",
            hk_proxy_enabled=False,
            protected_accounts={"secret_vip"},
        )
        with self.assertRaises(ProxyNotConfiguredError):
            ProxyRouter(disabled_cfg).resolve_proxy("secret_vip")

        # Drive env strips all proxy vars
        dirty_env = {
            "PATH": "/usr/bin",
            "HTTP_PROXY": "http://u1:p1_secret@183.87.153.212:10808",
            "HTTPS_PROXY": "http://u1:p1_secret@183.87.153.212:10808",
            "ALL_PROXY": "socks5://183.87.153.212:10808",
            "http_proxy": "http://localhost:8888",
            "https_proxy": "http://localhost:8888",
            "all_proxy": "socks5://localhost:8888",
        }
        clean_env = ProxyRouter.drive_env_without_proxy(dirty_env)
        self.assertEqual(clean_env, {"PATH": "/usr/bin"})

    def test_flexus_local_direct_skips_hairpin_proxy_for_protected_accounts(self) -> None:
        flexus_cfg = AppConfig(
            node_role="flexus",
            xdl_home=self.base / "flexus_home",
            hk_proxy_enabled=True,
            hk_proxy_host="183.87.153.212",
            hk_proxy_port=10808,
            hk_proxy_user="u1",
            hk_proxy_pass="p1_secret",
            protected_accounts={"secret_vip"},
        )
        self.assertTrue(flexus_cfg.hk_proxy_local_direct)
        self.assertEqual(flexus_cfg.primary_concurrency, 1)
        flexus_router = ProxyRouter(flexus_cfg, self.store)
        self.assertTrue(flexus_router.is_protected("secret_vip"))
        self.assertIsNone(flexus_router.resolve_proxy("secret_vip"))
        self.assertEqual(
            flexus_router.resolve_proxy("secret_vip", force_proxy=True),
            "http://u1:p1_secret@183.87.153.212:10808",
        )

    def test_downloader_low_disk_raises_disk_low(self) -> None:
        dl = TweetDownloader(self.cfg)
        with mock.patch("xdl.downloader.check_disk_headroom", return_value=(False, 512)):
            with self.assertRaises(DownloadError) as ctx:
                dl.download_tweet(
                    username="alice",
                    tweet_id="12345",
                    tweet_url="https://x.com/alice/status/12345",
                    task_id=7,
                )
        self.assertEqual(ctx.exception.error_type, ErrorType.DISK_LOW)

        ok, free_mb = check_disk_headroom(self.base / "nonexistent" / "nested", 1)
        self.assertTrue(ok)
        self.assertGreater(free_mb, 0)

    def test_downloader_config_no_archive_no_cli_proxy_and_collects_files(self) -> None:
        proxy_url = "http://u1:p1_secret@183.87.153.212:10808"
        captured: dict[str, object] = {}

        def fake_runner(cmd, **kwargs):
            captured["cmd"] = list(cmd)
            cfg_path = Path(cmd[cmd.index("--config") + 1])
            stage_dir = Path(cmd[cmd.index("-d") + 1])
            captured["gdl_cfg"] = json.loads(cfg_path.read_text(encoding="utf-8"))
            # Write valid media + .part + 0-byte file
            (stage_dir / "alice_2026-11-30_12345_001.jpg").write_bytes(b"jpeg-bytes")
            (stage_dir / "alice_2026-11-30_12345_002.mp4.part").write_bytes(b"partial")
            (stage_dir / "empty.mp4").write_bytes(b"")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        dl = TweetDownloader(self.cfg, runner=fake_runner)
        files, stage_dir = dl.download_tweet(
            username="alice",
            tweet_id="12345",
            tweet_url="https://x.com/alice/status/12345",
            task_id=42,
            proxy_url=proxy_url,
        )

        self.assertNotIn("--proxy", captured["cmd"])
        self.assertNotIn("p1_secret", " ".join(captured["cmd"]))
        gdl_cfg = captured["gdl_cfg"]
        self.assertNotIn("archive", gdl_cfg)
        self.assertEqual(gdl_cfg["extractor"]["proxy"], proxy_url)
        self.assertEqual(gdl_cfg["downloader"]["proxy"], proxy_url)

        self.assertEqual([f.name for f in files], ["alice_2026-11-30_12345_001.jpg"])
        self.assertTrue(stage_dir.is_dir())
        TweetDownloader.cleanup_stage_dir(stage_dir)
        self.assertFalse(stage_dir.exists())

    def test_downloader_cleans_stage_on_failure_and_sweeps_orphans(self) -> None:
        proxy_url = "http://u1:p1_secret@183.87.153.212:10808"

        def failing_runner(cmd, **kwargs):
            stage_dir = Path(cmd[cmd.index("-d") + 1])
            (stage_dir / "partial.mp4.part").write_bytes(b"123")
            return SimpleNamespace(returncode=1, stdout="", stderr="Connection refused")

        dl = TweetDownloader(self.cfg, runner=failing_runner)
        with self.assertRaises(DownloadError) as ctx:
            dl.download_tweet(
                username="alice",
                tweet_id="999",
                tweet_url="https://x.com/alice/status/999",
                task_id=5,
                proxy_url=proxy_url,
            )
        self.assertEqual(ctx.exception.error_type, ErrorType.PROXY_ERROR)
        self.assertFalse((self.cfg.temp_dir / "task_5_999").exists())

        # Orphan sweep preserves active prefixes
        active = self.cfg.temp_dir / "task_10_keep"
        orphan = self.cfg.temp_dir / "task_11_old"
        active.mkdir(parents=True, exist_ok=True)
        orphan.mkdir(parents=True, exist_ok=True)
        (orphan / "stale.mp4").write_bytes(b"abc")
        removed = sweep_orphan_temp_dirs(self.cfg.temp_dir, active_prefixes={"task_10_"})
        self.assertEqual(removed, 1)
        self.assertTrue(active.exists())
        self.assertFalse(orphan.exists())


if __name__ == "__main__":
    unittest.main()
