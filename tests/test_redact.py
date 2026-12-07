"""Unit tests for secret redaction, config/dotenv loading, cookie materialization, and logging."""

from __future__ import annotations

import base64
import gc
import json
import logging
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import x_downloader as legacy_xdl
import xdl_gui

from xdl.config import AppConfig, load_config, load_dotenv_file, materialize_cookies_file
from xdl.logging_setup import setup_logging
from xdl.redact import (
    GLOBAL_REDACTOR,
    REDACTED,
    RedactingFilter,
    RedactingFormatter,
    SecretRedactor,
    redact_mapping,
    redact_text,
    register_secrets,
)


class SecretRedactorTests(unittest.TestCase):
    def test_exact_registered_secrets_respect_min_length_and_longest_first(self) -> None:
        redactor = SecretRedactor()
        redactor.register("short")  # len == 5 -> ignored
        redactor.register("abc123")  # len == 6 -> registered
        redactor.register("abc123_longer_secret")

        out = redactor.redact("short abc123 and abc123_longer_secret!")
        self.assertIn("short", out)
        self.assertEqual(out, f"short {REDACTED} and {REDACTED}!")

    def test_register_many_and_patterns(self) -> None:
        redactor = SecretRedactor()
        redactor.register_many([None, "tiny", "my_custom_secret_value"])

        sample = (
            "secret=my_custom_secret_value "
            "auth_token=tok_abcdef123456; ct0=csrf_987654321 "
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
            "Proxy-Authorization: Basic dXNlcjpwYXNz "
            "token=cb_AbCdEf12345678 "
            "short_cb=cb_12345 "
            "proxy=socks5h://alice:s3cr3tpw@183.87.153.212:10808 "
            "http_proxy=http://bob:p4ss@proxy.local:8080"
        )
        redacted = redactor.redact(sample)

        self.assertNotIn("my_custom_secret_value", redacted)
        self.assertNotIn("tok_abcdef123456", redacted)
        self.assertNotIn("csrf_987654321", redacted)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", redacted)
        self.assertNotIn("dXNlcjpwYXNz", redacted)
        self.assertNotIn("cb_AbCdEf12345678", redacted)
        self.assertIn("cb_12345", redacted)
        self.assertIn("socks5h://***:***@183.87.153.212:10808", redacted)
        self.assertIn("http://***:***@proxy.local:8080", redacted)
        self.assertNotIn("s3cr3tpw", redacted)
        self.assertNotIn("p4ss", redacted)

    def test_cookie_headers_and_json_fields(self) -> None:
        redactor = SecretRedactor()
        text = (
            "Cookie: auth_token=secret123; ct0=csrf456\n"
            "Set-Cookie: session_id=xyz789; HttpOnly\n"
            '{"access_token": "ya29.secret", "refresh_token": "1//refresh", '
            '"client_secret": "GOCSPX-secret", "password": "pw!", "token": "t0k", "empty": ""}'
        )
        redacted = redactor.redact(text)
        self.assertNotIn("secret123", redacted)
        self.assertNotIn("csrf456", redacted)
        self.assertNotIn("xyz789", redacted)
        self.assertNotIn("ya29.secret", redacted)
        self.assertNotIn("1//refresh", redacted)
        self.assertNotIn("GOCSPX-secret", redacted)
        self.assertNotIn("pw!", redacted)
        self.assertNotIn("t0k", redacted)
        self.assertIn('"empty": ""', redacted)

    def test_redact_mapping_deep_and_non_mutating(self) -> None:
        redactor = SecretRedactor()
        redactor.register("supersecret99")
        original = {
            "password": "p1",
            "nested": {"access_token": "tok_abc", "note": "contains supersecret99"},
            "items": ["http://u:pw@host:1080", {"ct0": "c1"}],
            "count": 3,
        }
        scrubbed = redact_mapping(original, redactor=redactor)

        self.assertEqual(original["password"], "p1")
        self.assertEqual(scrubbed["password"], REDACTED)
        self.assertEqual(scrubbed["nested"]["access_token"], REDACTED)
        self.assertEqual(scrubbed["nested"]["note"], f"contains {REDACTED}")
        self.assertEqual(scrubbed["items"][0], "http://***:***@host:1080")
        self.assertEqual(scrubbed["items"][1]["ct0"], REDACTED)
        self.assertEqual(scrubbed["count"], 3)

    def test_logging_filter_and_formatter_scrub_args_and_exc_info(self) -> None:
        redactor = SecretRedactor()
        redactor.register("top_secret_token_99")

        logger = logging.getLogger("xdl.test.redact_filter")
        logger.handlers.clear()
        logger.setLevel(logging.DEBUG)
        logger.propagate = False

        records: list[str] = []

        class ListHandler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(self.format(record))

        handler = ListHandler()
        handler.addFilter(RedactingFilter(redactor=redactor))
        handler.setFormatter(RedactingFormatter("%(levelname)s:%(message)s", redactor=redactor))
        logger.addHandler(handler)

        logger.info("Connecting via %s with %s", "http://alice:secret@1.2.3.4:10808", "top_secret_token_99")
        try:
            raise RuntimeError("auth_token=cookie_val_12345 cb_SimularSecret99")
        except RuntimeError:
            logger.exception("Failure for %s", "ct0=csrf_val_12345")

        self.assertEqual(len(records), 2)
        self.assertIn("http://***:***@1.2.3.4:10808", records[0])
        self.assertNotIn("top_secret_token_99", records[0])
        self.assertNotIn("cookie_val_12345", records[1])
        self.assertNotIn("cb_SimularSecret99", records[1])
        self.assertNotIn("csrf_val_12345", records[1])


class ConfigAndLoggingTests(unittest.TestCase):
    def setUp(self) -> None:
        GLOBAL_REDACTOR.clear()

    def tearDown(self) -> None:
        GLOBAL_REDACTOR.clear()

    def test_load_dotenv_file_quotes_comments_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        "# Comment line",
                        "PLAIN_KEY=hello_world # inline comment",
                        'DOUBLE_QUOTED="line1\\nline2 # not a comment"',
                        "SINGLE_QUOTED='keep \\n literal # kept'",
                        "export EXPORTED_KEY=val#123",
                        "OVERRIDE_TEST=from_file",
                    ]
                ),
                encoding="utf-8",
            )
            prev = os.environ.get("OVERRIDE_TEST")
            os.environ["OVERRIDE_TEST"] = "from_env"
            try:
                parsed = load_dotenv_file(env_file, override=False)
                self.assertEqual(parsed["PLAIN_KEY"], "hello_world")
                self.assertEqual(parsed["DOUBLE_QUOTED"], "line1\nline2 # not a comment")
                self.assertEqual(parsed["SINGLE_QUOTED"], "keep \\n literal # kept")
                self.assertEqual(parsed["EXPORTED_KEY"], "val#123")
                self.assertEqual(os.environ["OVERRIDE_TEST"], "from_env")

                load_dotenv_file(env_file, override=True)
                self.assertEqual(os.environ["OVERRIDE_TEST"], "from_file")
            finally:
                for k in ("PLAIN_KEY", "DOUBLE_QUOTED", "SINGLE_QUOTED", "EXPORTED_KEY", "OVERRIDE_TEST"):
                    os.environ.pop(k, None)
                if prev is not None:
                    os.environ["OVERRIDE_TEST"] = prev

    def test_load_config_registers_secrets_and_parses_all_sections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "\n".join(
                    [
                        f"XDL_HOME={tmp}/xdl_home",
                        "XDL_NODE_ROLE=box",
                        "X_COOKIE_AUTH_TOKEN=auth_secret_abcdef",
                        "X_COOKIE_CT0=ct0_secret_123456",
                        "GDRIVE_CLIENT_SECRET=gdrive_secret_xyz",
                        "BOX_TOKEN=cb_box_secret_123456",
                        "HK_PROXY_URL=http://proxyu:proxypassword99@183.87.153.212:10808",
                        "PROTECTED_ACCOUNTS=@Alice, bob",
                        "XDL_WATCH_ACCOUNTS=@UserOne, usertwo",
                        "HK_PROXY_ALLOWED_DOMAINS=x.com,*.evil.com,video.twimg.com",
                    ]
                ),
                encoding="utf-8",
            )
            cfg = load_config(env_path=env_file, environ={"XDL_LOG_LEVEL": "DEBUG"})
            self.assertEqual(cfg.node_role, "box")
            self.assertEqual(cfg.gdrive_upload_profile, "fast")
            self.assertFalse(cfg.hk_proxy_local_direct)
            self.assertEqual(cfg.primary_concurrency, 2)
            self.assertEqual(cfg.log_level, "DEBUG")

            # Flexus primary defaults: concurrency=1, conservative rclone profile, local_direct=True
            flex_env = Path(tmp) / "flexus.env"
            flex_env.write_text(
                f"XDL_HOME={tmp}/flexus_home\nXDL_NODE_ROLE=flexus\n",
                encoding="utf-8",
            )
            flex_cfg = load_config(env_path=flex_env, environ={})
            self.assertEqual(flex_cfg.node_role, "flexus")
            self.assertEqual(flex_cfg.primary_concurrency, 1)
            self.assertEqual(flex_cfg.sg1_concurrency, 1)
            self.assertEqual(flex_cfg.gdrive_upload_profile, "conservative")
            self.assertTrue(flex_cfg.hk_proxy_local_direct)
            self.assertEqual(flex_cfg.heavy_count_threshold, 20)
            self.assertEqual(flex_cfg.heavy_size_mb_threshold, 500)

            # XDL_PRIMARY_CONCURRENCY overrides legacy XDL_SG1_CONCURRENCY
            conc_cfg = load_config(
                env_path=flex_env,
                environ={"XDL_SG1_CONCURRENCY": "3", "XDL_PRIMARY_CONCURRENCY": "1"},
            )
            self.assertEqual(conc_cfg.primary_concurrency, 1)
            self.assertEqual(cfg.protected_accounts, {"alice", "bob"})
            self.assertEqual(cfg.watch_accounts, ["UserOne", "usertwo"])
            self.assertNotIn("*.evil.com", cfg.hk_proxy_allowed_domains)
            self.assertIn("video.twimg.com", cfg.hk_proxy_allowed_domains)

            # Secrets registered in GLOBAL_REDACTOR; proxy scheme & host preserved.
            register_secrets()  # no-op check
            scrubbed = redact_text(
                "tok=auth_secret_abcdef ct=ct0_secret_123456 "
                "gd=gdrive_secret_xyz box=cb_box_secret_123456 "
                "url=http://proxyu:proxypassword99@183.87.153.212:10808"
            )
            self.assertNotIn("auth_secret_abcdef", scrubbed)
            self.assertNotIn("ct0_secret_123456", scrubbed)
            self.assertNotIn("gdrive_secret_xyz", scrubbed)
            self.assertNotIn("cb_box_secret_123456", scrubbed)
            self.assertNotIn("proxypassword99", scrubbed)
            self.assertIn("http://***:***@183.87.153.212:10808", scrubbed)

    def test_materialize_cookies_file_sources(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            cfg = AppConfig(
                xdl_home=home,
                x_cookie_auth_token="my_auth_token_123",
                x_cookie_ct0="my_ct0_value_456",
            )
            cookie_path = materialize_cookies_file(cfg)
            self.assertIsNotNone(cookie_path)
            assert cookie_path is not None
            self.assertEqual(cookie_path.name, "runtime_cookies.txt")
            content = cookie_path.read_text(encoding="utf-8")
            self.assertIn(".x.com\tTRUE\t/\tTRUE\t2147483647\tauth_token\tmy_auth_token_123", content)
            self.assertIn(".twitter.com\tTRUE\t/\tTRUE\t2147483647\tct0\tmy_ct0_value_456", content)

            # Base64 fallback
            raw_b64 = base64.b64encode(b"# Netscape HTTP Cookie File\n.x.com\tTRUE\t/\tTRUE\t0\tauth_token\tb64tok\n").decode()
            cfg_b64 = AppConfig(xdl_home=home / "b64", x_cookies_txt_b64=raw_b64)
            b64_path = materialize_cookies_file(cfg_b64)
            self.assertIsNotNone(b64_path)
            assert b64_path is not None
            self.assertIn("b64tok", b64_path.read_text(encoding="utf-8"))

            # Existing file fallback
            existing = Path(tmp) / "custom_cookies.txt"
            existing.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            cfg_file = AppConfig(xdl_home=home / "file", x_cookies_file=str(existing))
            self.assertEqual(materialize_cookies_file(cfg_file), existing)

            # None when unconfigured
            self.assertIsNone(materialize_cookies_file(AppConfig(xdl_home=home / "empty")))

    def test_setup_logging_rotates_and_redacts_file_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig(xdl_home=Path(tmp) / "home", log_level="INFO")
            register_secrets("logger_secret_abcdef")
            logger = setup_logging(cfg, component="unit_test")
            logger.info("Using secret logger_secret_abcdef via http://u:pw@1.2.3.4:10808")
            for h in logger.handlers:
                h.flush()
                h.close()

            log_file = cfg.log_dir / "unit_test.log"
            self.assertTrue(log_file.is_file())
            log_text = log_file.read_text(encoding="utf-8")
            self.assertNotIn("logger_secret_abcdef", log_text)
            self.assertNotIn("u:pw@", log_text)
            self.assertIn("http://***:***@1.2.3.4:10808", log_text)


class LegacyDownloaderAndGuiRedactionTests(unittest.TestCase):
    def test_x_downloader_read_log_tail_and_record_failure_redact_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            log_file = base / "gdl.log"
            log_file.write_text(
                "\n".join(
                    [
                        "[info] starting",
                        "[error] proxy http://alice:superpass99@183.87.153.212:10808 failed "
                        "auth_token=secret_auth_val ct0=secret_ct0_val cb_BoxSecret1234",
                    ]
                ),
                encoding="utf-8",
            )
            tail = legacy_xdl.read_log_tail(log_file)
            self.assertNotIn("superpass99", tail)
            self.assertNotIn("secret_auth_val", tail)
            self.assertNotIn("secret_ct0_val", tail)
            self.assertNotIn("cb_BoxSecret1234", tail)
            self.assertIn("http://***:***@183.87.153.212:10808", tail)

            saved_home = legacy_xdl.XDL_HOME
            saved_queue = legacy_xdl.QUEUE_FILE
            try:
                legacy_xdl.XDL_HOME = base / "xdl_home"
                legacy_xdl.QUEUE_FILE = legacy_xdl.XDL_HOME / "retry_queue.json"
                args = SimpleNamespace(media_type="all", max_duration=0, limit=0, media_only=False)
                raw_err = (
                    "Proxy failed socks5h://bob:pwSecret77@1.2.3.4:10808 "
                    "Cookie: auth_token=tok_xyz123; ct0=csrf_abc123"
                )
                legacy_xdl.record_failure("alice", str(base / "out"), args, raw_err)
                queue_data = json.loads(legacy_xdl.QUEUE_FILE.read_text(encoding="utf-8"))
                last_err = queue_data["items"][0]["last_error"]
                self.assertNotIn("pwSecret77", last_err)
                self.assertNotIn("tok_xyz123", last_err)
                self.assertNotIn("csrf_abc123", last_err)
                self.assertIn("socks5h://***:***@1.2.3.4:10808", last_err)
            finally:
                legacy_xdl.XDL_HOME = saved_home
                legacy_xdl.QUEUE_FILE = saved_queue

    def test_xdl_gui_run_gallery_puts_credentialed_proxy_in_config_and_scrubs_failures(self) -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            base = Path(tmp)
            xdl_home = base / "xdl_home"
            xdl_home.mkdir(parents=True, exist_ok=True)
            cookies_file = base / "cookies.txt"
            cookies_file.write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
            out_dir = base / "downloads"

            saved = (
                legacy_xdl.XDL_HOME,
                legacy_xdl.ARCHIVE_FILE,
                legacy_xdl.LEDGER_FILE,
                xdl_gui.STATE_FILE,
                xdl_gui.AUTH_FILE,
                xdl_gui.AUTH_DB_FILE,
            )
            legacy_xdl.XDL_HOME = xdl_home
            legacy_xdl.ARCHIVE_FILE = xdl_home / "archive.sqlite3"
            legacy_xdl.LEDGER_FILE = xdl_home / "downloads.sqlite3"
            xdl_gui.STATE_FILE = xdl_home / "gui_state.json"
            xdl_gui.AUTH_FILE = xdl_home / "auth.json"
            xdl_gui.AUTH_DB_FILE = xdl_home / "auth.sqlite3"
            legacy_xdl.ensure_download_store()

            captured: dict[str, object] = {}

            class FakeProc:
                def __init__(self, cmd: list[str], **_: object) -> None:
                    captured["cmd"] = list(cmd)
                    cfg_idx = cmd.index("--config") + 1
                    captured["config"] = json.loads(Path(cmd[cfg_idx]).read_text(encoding="utf-8"))
                    self.stdout = iter(
                        [
                            "[error] http://proxyu:SecretPass99@183.87.153.212:10808 auth_token=tok999\n",
                            "Failed to download alice_2026-01-01_123456789012345_1.jpg\n",
                        ]
                    )

                def wait(self) -> int:
                    return 1

                def terminate(self) -> None:
                    pass

            try:
                app = xdl_gui.AppState(
                    state_file=xdl_gui.STATE_FILE,
                    cloud_mode=False,
                    require_auth=False,
                    start_background=False,
                )
                settings = {
                    "output": str(out_dir),
                    "cookiesSource": "file",
                    "cookies": str(cookies_file),
                    "proxyMode": "manual",
                    "proxyAddr": "http://proxyu:SecretPass99@183.87.153.212:10808",
                    "mediaType": "all",
                    "incremental": False,
                }
                with (
                    mock.patch.object(xdl_gui.subprocess, "Popen", side_effect=FakeProc),
                    mock.patch.object(legacy_xdl, "backfill_directory", return_value={"files": 0, "archiveAdded": 0}),
                ):
                    ok, failures, _ = app._run_gallery(
                        item_id=1,
                        user="alice",
                        target="https://x.com/alice",
                        settings=settings,
                        is_tweet=False,
                    )

                self.assertFalse(ok)
                cmd = captured["cmd"]
                assert isinstance(cmd, list)
                self.assertNotIn("--proxy", cmd)
                self.assertFalse(any("SecretPass99" in part for part in cmd))
                cfg = captured["config"]
                assert isinstance(cfg, dict)
                self.assertEqual(
                    cfg["extractor"]["proxy"],
                    "http://proxyu:SecretPass99@183.87.153.212:10808",
                )
                self.assertEqual(
                    cfg["downloader"]["proxy"],
                    "http://proxyu:SecretPass99@183.87.153.212:10808",
                )
                self.assertEqual(len(failures), 1)
                self.assertNotIn("SecretPass99", failures[0]["note"])
                self.assertNotIn("tok999", failures[0]["note"])
            finally:
                gc.collect()
                (
                    legacy_xdl.XDL_HOME,
                    legacy_xdl.ARCHIVE_FILE,
                    legacy_xdl.LEDGER_FILE,
                    xdl_gui.STATE_FILE,
                    xdl_gui.AUTH_FILE,
                    xdl_gui.AUTH_DB_FILE,
                ) = saved


if __name__ == "__main__":
    unittest.main()
