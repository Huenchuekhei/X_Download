"""Unit tests for Drive path layout, strict link verification gate, and post-verify temp cleanup."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from xdl.config import AppConfig
from xdl.db import QueueStore, TaskStatus
from xdl.downloader import TweetDownloader
from xdl.drive_uploader import (
    DriveUploader,
    UploadedFileRecord,
    extract_tweet_month,
    format_archive_subpath,
    resolve_rclone_profile,
    seed_store_from_drive,
)
from xdl.errors import DriveUploadError, ErrorType


class ArchiveSubpathTests(unittest.TestCase):
    def test_extract_tweet_month_and_subpath_format(self) -> None:
        cfg = AppConfig(
            rclone_remote="gdrive",
            gdrive_root_dir="X视频归档",
            gdrive_date_source="tweet",
        )
        # Uses tweet publish date YYYY-MM even if current wall clock is different
        user_dir, month, remote_dir = format_archive_subpath(
            "@Alice",
            "2025-08-19T14:22:00Z",
            cfg,
            now=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        self.assertEqual(user_dir, "@Alice")
        self.assertEqual(month, "2025-08")
        self.assertEqual(remote_dir, "gdrive:X视频归档/@Alice/2025-08")

        # Snowflake ID fallback when tweet_date is empty:
        # 2024-03-15T00:00:00Z -> offset_ms = (1710460800000 - 1288834974657) << 22
        ts_ms = int(datetime(2024, 3, 15, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
        snowflake_id = str((ts_ms - 1288834974657) << 22)
        self.assertEqual(extract_tweet_month("", snowflake_id, date_source="tweet"), "2024-03")

        # Upload date source ignores tweet_date and uses now
        self.assertEqual(
            extract_tweet_month(
                "2024-03-15",
                snowflake_id,
                date_source="upload",
                now=datetime(2026, 12, 5, tzinfo=timezone.utc),
            ),
            "2026-12",
        )


class DriveStrictGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.xdl_home = self.base / "xdl_home"
        self.temp_dir = self.base / "tmp"
        self.xdl_home.mkdir(parents=True, exist_ok=True)
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        self.rclone_conf = self.xdl_home / "rclone.conf"
        self.cfg = AppConfig(
            xdl_home=self.xdl_home,
            temp_dir=self.temp_dir,
            rclone_config_path=self.rclone_conf,
            queue_db_path=self.xdl_home / "queue.sqlite3",
            rclone_remote="gdrive",
            gdrive_root_dir="X视频归档",
        )
        self.store = QueueStore(self.cfg.queue_db_path)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _write_rclone_conf(self, *, with_token: bool = True) -> None:
        lines = ["[gdrive]", "type = drive", "scope = drive"]
        if with_token:
            token_json = json.dumps({"access_token": "tok_drive_test", "expiry": "2099-01-01T00:00:00Z"})
            lines.append(f"token = {token_json}")
        self.rclone_conf.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _make_stage_file(self, name: str = "alice_2026-11-30_1001_001.mp4", content: bytes = b"video-data") -> Path:
        stage = self.temp_dir / "task_1_1001"
        stage.mkdir(parents=True, exist_ok=True)
        p = stage / name
        p.write_bytes(content)
        return p

    def test_upload_uses_rclone_copy_checksum_and_strips_hk_proxy_env(self) -> None:
        self._write_rclone_conf(with_token=True)
        local_file = self._make_stage_file()

        recorded_calls: list[tuple[list[str], dict[str, str]]] = []

        def fake_rclone(cmd, **kwargs):
            recorded_calls.append((list(cmd), dict(kwargs.get("env") or {})))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_api(url: str, token: str) -> dict:
            self.assertEqual(token, "tok_drive_test")
            q = parse_qs(urlsplit(url).query)["q"][0]
            if "mimeType = 'application/vnd.google-apps.folder'" in q:
                if "'root' in parents" in q and "X视频归档" in q:
                    return {"files": [{"id": "FID_ROOT", "name": "X视频归档"}]}
                if "'FID_ROOT' in parents" in q and "@alice" in q:
                    return {"files": [{"id": "FID_USER", "name": "@alice"}]}
                if "'FID_USER' in parents" in q and "2026-11" in q:
                    return {"files": [{"id": "FID_MONTH", "name": "2026-11"}]}
                return {"files": []}
            if "'FID_MONTH' in parents" in q and local_file.name in q:
                return {
                    "files": [
                        {
                            "id": "FILE_ID_1001",
                            "name": local_file.name,
                            "mimeType": "video/mp4",
                            "size": str(len(b"video-data")),
                            "webViewLink": "https://drive.google.com/file/d/FILE_ID_1001/view",
                        }
                    ]
                }
            return {"files": []}

        uploader = DriveUploader(self.cfg, rclone_runner=fake_rclone, api_request_fn=fake_api)

        with mock.patch.dict(
            os.environ,
            {
                "HTTP_PROXY": "http://u:p@183.87.153.212:10808",
                "HTTPS_PROXY": "http://u:p@183.87.153.212:10808",
                "ALL_PROXY": "socks5://183.87.153.212:10808",
            },
        ):
            records = uploader.upload_and_verify(
                [local_file],
                username="alice",
                tweet_id="1001",
                tweet_date="2026-11-30",
            )

        self.assertEqual(len(recorded_calls), 1)
        cmd, env = recorded_calls[0]
        self.assertEqual(cmd[1], "copy")
        self.assertNotIn("move", cmd)
        self.assertIn("--checksum", cmd)
        self.assertEqual(cmd[3], "gdrive:X视频归档/@alice/2026-11")
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            self.assertNotIn(key, env)

        self.assertEqual(len(records), 1)
        rec = records[0]
        self.assertEqual(rec.file_id, "FILE_ID_1001")
        self.assertEqual(rec.web_view_link, "https://drive.google.com/file/d/FILE_ID_1001/view")
        self.assertEqual(rec.drive_path, "gdrive:X视频归档/@alice/2026-11/alice_2026-11-30_1001_001.mp4")
        self.assertEqual(rec.size_bytes, 10)
        self.assertEqual(rec.to_db_dict()["file_id"], "FILE_ID_1001")
        # Uploader itself does not delete local temp before caller commits DB
        self.assertTrue(local_file.exists())

    def test_strict_gate_rejects_missing_webviewlink_or_file_id_in_drive_api(self) -> None:
        self._write_rclone_conf(with_token=True)
        local_file = self._make_stage_file()

        def fake_rclone(cmd, **kwargs):
            # Ensure lsjson fallback is NOT used to synthesize a missing Drive API webViewLink
            if "lsjson" in cmd:
                raise AssertionError("Should not fall back to lsjson when Drive API returned incomplete record")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        def fake_api_missing_link(url: str, token: str) -> dict:
            q = parse_qs(urlsplit(url).query)["q"][0]
            if "mimeType = 'application/vnd.google-apps.folder'" in q:
                if "'root' in parents" in q and "X视频归档" in q:
                    return {"files": [{"id": "FID_ROOT", "name": "X视频归档"}]}
                if "'FID_ROOT' in parents" in q and "@alice" in q:
                    return {"files": [{"id": "FID_USER", "name": "@alice"}]}
                if "'FID_USER' in parents" in q and "2026-11" in q:
                    return {"files": [{"id": "FID_MONTH", "name": "2026-11"}]}
                return {"files": []}
            return {
                "files": [
                    {
                        "id": "FILE_ID_1001",
                        "name": local_file.name,
                        "mimeType": "video/mp4",
                        "size": "10",
                        # webViewLink intentionally omitted
                    }
                ]
            }

        uploader = DriveUploader(self.cfg, rclone_runner=fake_rclone, api_request_fn=fake_api_missing_link)
        with self.assertRaises(DriveUploadError) as ctx:
            uploader.upload_and_verify(
                [local_file],
                username="alice",
                tweet_id="1001",
                tweet_date="2026-11-30",
            )
        self.assertEqual(ctx.exception.error_type, ErrorType.DRIVE_LINK_VERIFY_FAILED)
        # Local file MUST remain intact on verification failure
        self.assertTrue(local_file.exists())

        # Empty file_id or zero size must also be rejected
        for bad_item in (
            {
                "id": "",
                "name": local_file.name,
                "size": "10",
                "webViewLink": "https://drive.google.com/file/d/X/view",
            },
            {
                "id": "FILE_ID_1001",
                "name": local_file.name,
                "size": "0",
                "webViewLink": "https://drive.google.com/file/d/FILE_ID_1001/view",
            },
        ):
            def fake_api_bad(url: str, token: str, payload=bad_item) -> dict:
                q = parse_qs(urlsplit(url).query)["q"][0]
                if "mimeType = 'application/vnd.google-apps.folder'" in q:
                    if "'root' in parents" in q:
                        return {"files": [{"id": "FID_ROOT", "name": "X视频归档"}]}
                    if "'FID_ROOT' in parents" in q:
                        return {"files": [{"id": "FID_USER", "name": "@alice"}]}
                    return {"files": [{"id": "FID_MONTH", "name": "2026-11"}]}
                return {"files": [payload]}

            bad_uploader = DriveUploader(self.cfg, rclone_runner=fake_rclone, api_request_fn=fake_api_bad)
            with self.assertRaises(DriveUploadError) as bad_ctx:
                bad_uploader.upload_and_verify(
                    [local_file],
                    username="alice",
                    tweet_id="1001",
                    tweet_date="2026-11-30",
                )
            self.assertEqual(bad_ctx.exception.error_type, ErrorType.DRIVE_LINK_VERIFY_FAILED)

    def test_rclone_copy_rate_limit_classified(self) -> None:
        self._write_rclone_conf(with_token=True)
        local_file = self._make_stage_file()

        def rclone_429(cmd, **kwargs):
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="googleapi: Error 403: userRateLimitExceeded",
            )

        uploader = DriveUploader(self.cfg, rclone_runner=rclone_429)
        with self.assertRaises(DriveUploadError) as ctx:
            uploader.upload_and_verify(
                [local_file],
                username="alice",
                tweet_id="1001",
                tweet_date="2026-11-30",
            )
        self.assertEqual(ctx.exception.error_type, ErrorType.DRIVE_RATE_LIMIT)

    def test_lsjson_fallback_synthesizes_link_only_with_real_id_and_rejects_empty_id(self) -> None:
        self._write_rclone_conf(with_token=False)
        local_file = self._make_stage_file()

        def rclone_ok_lsjson(cmd, **kwargs):
            if cmd[1] == "copy":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[1] == "lsjson":
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([
                        {
                            "Name": local_file.name,
                            "ID": "REAL_DRIVE_ID_77",
                            "Size": 10,
                            "MimeType": "video/mp4",
                            "IsDir": False,
                        }
                    ]),
                    stderr="",
                )
            raise AssertionError(f"Unexpected cmd: {cmd}")

        uploader = DriveUploader(self.cfg, rclone_runner=rclone_ok_lsjson)
        records = uploader.upload_and_verify(
            [local_file],
            username="alice",
            tweet_id="1001",
            tweet_date="2026-11-30",
        )
        self.assertEqual(records[0].file_id, "REAL_DRIVE_ID_77")
        self.assertEqual(records[0].web_view_link, "https://drive.google.com/file/d/REAL_DRIVE_ID_77/view")

        # Empty ID in lsjson -> strict gate rejects
        def rclone_empty_id_lsjson(cmd, **kwargs):
            if cmd[1] == "copy":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps([
                    {
                        "Name": local_file.name,
                        "ID": "",
                        "Size": 10,
                        "IsDir": False,
                    }
                ]),
                stderr="",
            )

        bad_uploader = DriveUploader(self.cfg, rclone_runner=rclone_empty_id_lsjson)
        with self.assertRaises(DriveUploadError) as ctx:
            bad_uploader.upload_and_verify(
                [local_file],
                username="alice",
                tweet_id="1001",
                tweet_date="2026-11-30",
            )
        self.assertEqual(ctx.exception.error_type, ErrorType.DRIVE_LINK_VERIFY_FAILED)

    def test_local_temp_deleted_only_after_strict_verify_and_db_commit(self) -> None:
        self._write_rclone_conf(with_token=False)
        task_id = self.store.enqueue_tweet_task(
            username="alice",
            tweet_id="2002",
            tweet_url="https://x.com/alice/status/2002",
            tweet_created_at="2026-11-30",
            is_heavy=False,
        )
        claimed = self.store.claim_next_light_task()
        self.assertIsNotNone(claimed)

        def fake_dl_runner(cmd, **kwargs):
            stage_dir = Path(cmd[cmd.index("-d") + 1])
            (stage_dir / "alice_2026-11-30_2002_001.jpg").write_bytes(b"img-bytes")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        dl = TweetDownloader(self.cfg, runner=fake_dl_runner)
        files, stage_dir = dl.download_tweet(
            username="alice",
            tweet_id="2002",
            tweet_url="https://x.com/alice/status/2002",
            task_id=task_id,
        )
        self.assertTrue(files[0].exists())

        # Step 1: Failing Drive verification keeps temp files & leaves task uncompleted
        def failing_lsjson_rclone(cmd, **kwargs):
            if cmd[1] == "copy":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")

        bad_uploader = DriveUploader(self.cfg, rclone_runner=failing_lsjson_rclone)
        with self.assertRaises(DriveUploadError):
            bad_uploader.upload_and_verify(files, username="alice", tweet_id="2002", tweet_date="2026-11-30")
        self.assertTrue(files[0].exists())
        self.assertFalse(self.store.is_tweet_completed("2002"))

        # Step 2: Successful verification -> commit to QueueStore -> delete local temp
        def good_lsjson_rclone(cmd, **kwargs):
            if cmd[1] == "copy":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps([
                    {
                        "Name": files[0].name,
                        "ID": "DRIVE_2002_ID",
                        "Size": 9,
                        "MimeType": "image/jpeg",
                        "IsDir": False,
                    }
                ]),
                stderr="",
            )

        good_uploader = DriveUploader(self.cfg, rclone_runner=good_lsjson_rclone)
        records = good_uploader.upload_and_verify(
            files,
            username="alice",
            tweet_id="2002",
            tweet_date="2026-11-30",
        )
        self.store.complete_tweet_task(
            task_id,
            drive_primary_url=records[0].web_view_link,
            files=[r.to_db_dict() for r in records],
            total_bytes=sum(r.size_bytes for r in records),
            completed_by="sg1",
        )
        self.assertTrue(self.store.is_tweet_completed("2002"))
        self.assertEqual(self.store.summary()["by_status"][TaskStatus.COMPLETED.value], 1)

        TweetDownloader.cleanup_stage_dir(stage_dir)
        self.assertFalse(stage_dir.exists())

    def test_sync_legacy_ledger_best_effort(self) -> None:
        uploader = DriveUploader(self.cfg)
        records = [
            UploadedFileRecord(
                filename="alice_2026-11-30_1001_001.mp4",
                file_id="FID_1",
                web_view_link="https://drive.google.com/file/d/FID_1/view",
                drive_path="gdrive:X视频归档/@alice/2026-11/alice_2026-11-30_1001_001.mp4",
                size_bytes=1234,
                mime_type="video/mp4",
            )
        ]
        with mock.patch("x_downloader.mark_media_cloud_synced", return_value=1) as mock_sync:
            updated = uploader.sync_legacy_ledger("alice", "1001", records)
        self.assertEqual(updated, 1)
        entries = mock_sync.call_args[0][0]
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0]["localDeleted"])
        self.assertEqual(entries[0]["cloudFileId"], "FID_1")
        self.assertEqual(entries[0]["cloudUrl"], "https://drive.google.com/file/d/FID_1/view")

        # Best-effort: does not propagate exceptions
        with mock.patch("x_downloader.mark_media_cloud_synced", side_effect=RuntimeError("db locked")):
            self.assertEqual(uploader.sync_legacy_ledger("alice", "1001", records), 0)

    def test_rclone_profile_flags_injected_in_upload_cmd(self) -> None:
        self._write_rclone_conf(with_token=False)
        local_file = self._make_stage_file("alice_2026-11-30_1009_001.mp4")

        cons = resolve_rclone_profile("conservative")
        self.assertEqual(cons["transfers"], 2)
        self.assertEqual(cons["buffer_size"], "4M")
        self.assertEqual(cons["drive_chunk_size"], "16M")

        flex_cfg = AppConfig(
            node_role="flexus",
            xdl_home=self.xdl_home,
            temp_dir=self.temp_dir,
            rclone_config_path=self.rclone_conf,
            queue_db_path=self.xdl_home / "queue_prof.sqlite3",
        )
        self.assertEqual(flex_cfg.gdrive_upload_profile, "conservative")

        captured_cmds: list[list[str]] = []

        def fake_rclone(cmd, **kwargs):
            captured_cmds.append(list(cmd))
            if cmd[1] == "lsjson":
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps(
                        [{"Name": local_file.name, "ID": "FID_1009", "Size": 10, "IsDir": False}]
                    ),
                    stderr="",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        uploader = DriveUploader(flex_cfg, rclone_runner=fake_rclone)
        uploader.upload_and_verify([local_file], username="alice", tweet_id="1009", tweet_date="2026-11-30")
        copy_cmd = captured_cmds[0]
        self.assertEqual(copy_cmd[1], "copy")
        self.assertEqual(copy_cmd[copy_cmd.index("--transfers") + 1], "2")
        self.assertEqual(copy_cmd[copy_cmd.index("--buffer-size") + 1], "4M")
        self.assertEqual(copy_cmd[copy_cmd.index("--drive-chunk-size") + 1], "16M")

    def test_seed_store_from_drive_primary_and_extra_root_prevents_resync(self) -> None:
        self._write_rclone_conf(with_token=False)
        self.store.upsert_account("alice", protected=True, enabled=True)

        def fake_rclone(cmd, **kwargs):
            target = next((part for part in cmd if part.startswith("gdrive:")), "")
            if target == "gdrive:X视频归档":
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([
                        {
                            "Path": "@alice/2026-11/alice_2026-11-01_1900000000000001_001.mp4",
                            "Name": "alice_2026-11-01_1900000000000001_001.mp4",
                            "ID": "FID_A1",
                            "Size": 5000,
                            "MimeType": "video/mp4",
                            "IsDir": False,
                        },
                        {
                            "Path": "@alice/2026-11/alice_2026-11-01_1900000000000001_002.jpg",
                            "Name": "alice_2026-11-01_1900000000000001_002.jpg",
                            "ID": "FID_A2",
                            "Size": 800,
                            "MimeType": "image/jpeg",
                            "IsDir": False,
                        },
                        {
                            "Path": "@bob/2026-10/bob_2026-10-15_1800000000000009_001.jpg",
                            "Name": "bob_2026-10-15_1800000000000009_001.jpg",
                            "ID": "FID_B9",
                            "Size": 1200,
                            "MimeType": "image/jpeg",
                            "IsDir": False,
                        },
                    ]),
                    stderr="",
                )
            if target == "gdrive:X_Download":
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([
                        {
                            "Path": "alice/alice_2025-09-10_1700000000000005_001.mp4",
                            "Name": "alice_2025-09-10_1700000000000005_001.mp4",
                            "ID": "FID_A_OLD",
                            "Size": 9000,
                            "MimeType": "video/mp4",
                            "IsDir": False,
                        }
                    ]),
                    stderr="",
                )
            return SimpleNamespace(returncode=1, stdout="", stderr="directory not found")

        uploader = DriveUploader(self.cfg, rclone_runner=fake_rclone)
        with mock.patch.object(uploader, "sync_legacy_ledger", return_value=1) as mock_legacy:
            dry = seed_store_from_drive(
                self.store,
                self.cfg,
                uploader=uploader,
                extra_roots=["X_Download", "MissingLegacyRoot"],
                dry_run=True,
            )
            self.assertTrue(dry["dry_run"])
            self.assertEqual(dry["tweets_found"], 3)
            self.assertEqual(dry["tweets_seeded"], 3)
            self.assertFalse(self.store.is_tweet_completed("1900000000000001"))

            res = seed_store_from_drive(
                self.store,
                self.cfg,
                uploader=uploader,
                extra_roots=["X_Download", "MissingLegacyRoot"],
                dry_run=False,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["files_scanned"], 4)
        self.assertEqual(res["tweets_found"], 3)
        self.assertEqual(res["tweets_seeded"], 3)
        self.assertEqual(res["accounts_found"], 2)
        self.assertEqual(res["accounts_marked_backfilled"], 2)
        self.assertEqual(mock_legacy.call_count, 3)

        # Completed tweets & backfill markers populated; existing protected flag on alice preserved!
        self.assertTrue(self.store.is_tweet_completed("1900000000000001"))
        self.assertTrue(self.store.is_tweet_completed("1700000000000005"))
        self.assertTrue(self.store.is_tweet_completed("1800000000000009"))
        alice = self.store.get_account("alice")
        assert alice is not None
        self.assertEqual(alice["backfill_completed"], 1)
        self.assertEqual(alice["protected"], 1)
        self.assertEqual(alice["last_tweet_id"], "1900000000000001")
        bob = self.store.get_account("bob")
        assert bob is not None
        self.assertEqual(bob["backfill_completed"], 1)
        self.assertEqual(bob["last_tweet_id"], "1800000000000009")

        # Enqueue attempt for seeded tweet must return None (deduped!)
        self.assertIsNone(self.store.enqueue_tweet_task("alice", "1900000000000001"))

        # Re-seeding is idempotent
        with mock.patch.object(uploader, "sync_legacy_ledger", return_value=0):
            res2 = seed_store_from_drive(
                self.store,
                self.cfg,
                uploader=uploader,
                extra_roots=["X_Download"],
            )
        self.assertEqual(res2["tweets_seeded"], 0)
        self.assertEqual(res2["tweets_already_present"], 3)


if __name__ == "__main__":
    unittest.main()
