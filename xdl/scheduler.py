"""Primary scheduler: 6h incremental sync, light worker pool, heavy batching, and Box lifecycle."""

from __future__ import annotations

import logging
import shutil
import signal
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from xdl.box_controller import BoxController, RemoteWorkerDriver, create_altare_driver
from xdl.config import AppConfig, load_config, materialize_cookies_file
from xdl.db import QueueStore, TaskStatus
from xdl.errors import (
    DriveUploadError,
    ErrorType,
    PERMANENT_ERROR_TYPES,
    XdlError,
    classify_download_error,
    classify_drive_error,
    compute_backoff_seconds,
    is_account_unavailable_error,
)
from xdl.logging_setup import setup_logging
from xdl.proxy_router import ProxyRouter
from xdl.redact import redact_text

logger = logging.getLogger("xdl.scheduler")


def _is_backfill_task(task: dict[str, Any]) -> bool:
    kind = str(task.get("task_type") or task.get("task_kind") or "").strip().lower()
    return kind in {"account_backfill", "backfill"}


def _parse_task_timestamp(task: dict[str, Any]) -> float | None:
    for key in ("created_at_ts", "enqueued_at"):
        val = task.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    for key in ("created_at", "updated_at"):
        raw = task.get(key)
        if isinstance(raw, (int, float)):
            return float(raw)
        if isinstance(raw, str) and raw.strip():
            s = raw.strip()
            try:
                return float(s)
            except ValueError:
                pass
            try:
                if s.endswith("Z"):
                    s = s[:-1] + "+00:00"
                dt = datetime.fromisoformat(s)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except ValueError:
                continue
    return None


def _to_uploaded_records(files: list[dict[str, Any]]) -> list[Any]:
    try:
        from xdl.drive_uploader import UploadedFileRecord

        cls: Any = UploadedFileRecord
    except ImportError:
        cls = None

    records: list[Any] = []
    for f in files:
        filename = str(f.get("filename", "") or "")
        file_id = str(f.get("file_id", "") or "")
        web_view_link = str(f.get("web_view_link", "") or "")
        drive_path = str(f.get("drive_path", "") or "")
        size_bytes = int(f.get("size_bytes", 0) or 0)
        mime_type = str(f.get("mime_type", "") or "")
        if cls is not None:
            records.append(
                cls(
                    filename=filename,
                    file_id=file_id,
                    web_view_link=web_view_link,
                    drive_path=drive_path,
                    size_bytes=size_bytes,
                    mime_type=mime_type,
                )
            )
        else:
            dict_copy = dict(f)
            records.append(
                SimpleNamespace(
                    filename=filename,
                    file_id=file_id,
                    web_view_link=web_view_link,
                    drive_path=drive_path,
                    size_bytes=size_bytes,
                    mime_type=mime_type,
                    to_db_dict=lambda d=dict_copy: dict(d),
                )
            )
    return records


def _validate_records(records: list[Any]) -> tuple[str, list[dict[str, Any]], int]:
    if not records:
        raise DriveUploadError(
            ErrorType.DRIVE_LINK_VERIFY_FAILED,
            "Drive upload returned no verified file records",
        )
    file_dicts: list[dict[str, Any]] = []
    total_bytes = 0
    for idx, rec in enumerate(records):
        if hasattr(rec, "to_db_dict"):
            d = rec.to_db_dict()
        elif isinstance(rec, dict):
            d = dict(rec)
        else:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                f"Uploaded record[{idx}] has unsupported type {type(rec).__name__}",
            )
        fid = str(d.get("file_id", "") or "").strip()
        link = str(d.get("web_view_link", "") or "").strip()
        if not fid or not link:
            raise DriveUploadError(
                ErrorType.DRIVE_LINK_VERIFY_FAILED,
                f"Uploaded record[{idx}] missing non-empty file_id or web_view_link",
            )
        file_dicts.append(d)
        total_bytes += int(d.get("size_bytes", 0) or 0)
    return str(file_dicts[0]["web_view_link"]).strip(), file_dicts, total_bytes


class Scheduler:
    """Primary orchestration loop: sync, light worker pool, heavy Box batching, and keepalive."""

    def __init__(
        self,
        cfg: AppConfig,
        *,
        store: QueueStore | None = None,
        proxy_router: ProxyRouter | None = None,
        downloader: Any = None,
        uploader: Any = None,
        box_controller: BoxController | None = None,
        altare_driver: RemoteWorkerDriver | None = None,
        probe_fn: Any = None,
        classify_fn: Any = None,
        time_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.cfg = cfg
        self.store = store or QueueStore(cfg.queue_db_path or (cfg.xdl_home / "queue.sqlite3"))
        self.proxy_router = proxy_router or ProxyRouter(cfg, store=self.store)
        self._downloader = downloader
        self._uploader = uploader
        self._altare_driver = altare_driver
        self._probe_fn = probe_fn
        self._classify_fn = classify_fn
        self.time_fn = time_fn
        self.sleep_fn = sleep_fn
        self._sync_state_lock = threading.Lock()
        self._sync_exec_lock = threading.Lock()
        self._cookies_lock = threading.Lock()
        self._sync_thread: threading.Thread | None = None
        self._sync_running: bool = False
        self._sync_stop_event = threading.Event()
        self._pending_sync_result: dict[str, Any] | None = None
        self.box_controller = box_controller or BoxController(
            cfg,
            self.store,
            sleep_fn=sleep_fn,
            time_fn=time_fn,
        )

    def _materialize_cookies_safe(self) -> Path | None:
        with self._cookies_lock:
            return materialize_cookies_file(self.cfg)

    def is_sync_running(self) -> bool:
        """Return True while a decoupled background incremental sync round is active."""
        with self._sync_state_lock:
            return bool(self._sync_running or (self._sync_thread is not None and self._sync_thread.is_alive()))

    def wait_for_sync(self, timeout: float | None = None) -> bool:
        """Wait for any active background incremental sync thread to finish."""
        with self._sync_state_lock:
            thread = self._sync_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        return not self.is_sync_running()

    def _background_sync_runner(self, now_ts: float) -> None:
        try:
            result = self.run_incremental_sync(now=now_ts)
            with self._sync_state_lock:
                self._pending_sync_result = result
        except Exception as exc:
            redacted = redact_text(str(exc))
            logger.error("Background incremental sync failed: %s", redacted, exc_info=True)
            try:
                self.store.set_state("sync_last_error", redacted)
            except sqlite3.ProgrammingError:
                pass
        finally:
            with self._sync_state_lock:
                self._sync_running = False
                self._sync_thread = None

    def _start_incremental_sync_async(self, *, now: float) -> bool:
        """Start incremental sync in a single background daemon thread if not already running."""
        with self._sync_state_lock:
            if self._sync_running or (self._sync_thread is not None and self._sync_thread.is_alive()):
                return False
            self._sync_running = True
            thread = threading.Thread(
                target=self._background_sync_runner,
                args=(float(now),),
                name="xdl-incremental-sync",
                daemon=True,
            )
            self._sync_thread = thread
        try:
            thread.start()
        except Exception:
            with self._sync_state_lock:
                self._sync_running = False
                self._sync_thread = None
            raise
        return True

    def _get_altare_driver(self) -> RemoteWorkerDriver:
        if self._altare_driver is None:
            self._altare_driver = create_altare_driver(self.cfg)
        return self._altare_driver

    def _get_downloader(self) -> Any:
        if self._downloader is None:
            from xdl.downloader import TweetDownloader

            self._downloader = TweetDownloader(self.cfg)
        return self._downloader

    def _get_uploader(self, *, required: bool = True) -> Any:
        if self._uploader is None:
            try:
                from xdl.drive_uploader import DriveUploader

                self._uploader = DriveUploader(self.cfg)
            except ImportError:
                if required:
                    raise
                return None
        return self._uploader

    def _get_probe_fn(self) -> Any:
        if self._probe_fn is None:
            from xdl.probe import probe_account_incremental

            self._probe_fn = probe_account_incremental
        return self._probe_fn

    def _get_classify_fn(self) -> Any:
        if self._classify_fn is None:
            from xdl.classifier import classify_batch

            self._classify_fn = classify_batch
        return self._classify_fn

    def _cleanup_stage(self, downloader: Any, stage_dir: Path | None) -> None:
        if stage_dir is None:
            return
        try:
            if hasattr(downloader, "cleanup_stage_dir"):
                downloader.cleanup_stage_dir(stage_dir)
                return
        except Exception:
            pass
        try:
            from xdl.downloader import TweetDownloader

            TweetDownloader.cleanup_stage_dir(stage_dir)
            return
        except Exception:
            pass
        shutil.rmtree(stage_dir, ignore_errors=True)

    def _sweep_temp_dir(self) -> None:
        temp_dir = self.cfg.temp_dir
        if temp_dir is None:
            return
        temp_dir.mkdir(parents=True, exist_ok=True)
        prefixes = ("xdl_stage_", "stage_")
        try:
            from xdl.downloader import sweep_orphan_temp_dirs

            sweep_orphan_temp_dirs(temp_dir)
        except ImportError:
            prefixes = ("task_", "xdl_stage_", "stage_")

        for entry in temp_dir.iterdir():
            if entry.is_dir() and entry.name.startswith(prefixes):
                shutil.rmtree(entry, ignore_errors=True)

    def _ensure_backfill_heavy(self, task_id: int) -> None:
        if hasattr(self.store, "_conn") and hasattr(self.store, "_lock"):
            with self.store._lock:
                row = self.store._conn.execute(
                    "SELECT status FROM tasks WHERE id = ?", (int(task_id),)
                ).fetchone()
            if row is not None and row["status"] == TaskStatus.PENDING_LIGHT.value:
                self.store.requeue_task_to_heavy(task_id, heavy_reason="account_backfill")
        else:
            self.store.requeue_task_to_heavy(task_id, heavy_reason="account_backfill")

    def startup_recover(self) -> dict[str, Any]:
        """Sync config accounts, recover interrupted tasks, sweep orphan temps, and sleep orphan Box."""
        synced_accounts = 0
        for username in self.cfg.watch_accounts:
            norm = username.strip().lstrip("@").lower()
            if not norm:
                continue
            is_prot = norm in self.cfg.protected_accounts
            self.store.upsert_account(
                norm,
                protected=is_prot,
                enabled=None,
                media_type=self.cfg.default_media_type,
                max_duration=self.cfg.default_max_duration,
            )
            synced_accounts += 1

        for prot_user in self.cfg.protected_accounts:
            existing = self.store.get_account(prot_user)
            if existing is not None and not bool(existing.get("protected")):
                self.store.upsert_account(prot_user, protected=True)

        now_ts = float(self.time_fn())
        self.store.set_state("sync_in_progress", "false")
        expired_reclaimed = self.store.reclaim_expired_leases(now=now_ts, cfg=self.cfg)
        recovered = self.store.recover_interrupted_state(now=now_ts)
        self._sweep_temp_dir()
        orphan_slept = self.box_controller.ensure_orphan_asleep()

        logger.info(
            "Startup recovery complete: synced_accounts=%d, expired_leases_reclaimed=%s, recovered=%s, orphan_box_slept=%s",
            synced_accounts,
            expired_reclaimed,
            recovered,
            orphan_slept,
        )
        return {
            "synced_accounts": synced_accounts,
            "expired_leases_reclaimed": expired_reclaimed,
            "recovered": recovered,
            "orphan_box_slept": orphan_slept,
        }

    def should_flush_heavy_batch(
        self,
        pending_heavy: list[dict[str, Any]],
        *,
        now: float | None = None,
        sync_round_just_finished: bool = False,
    ) -> tuple[bool, str]:
        """Decide whether pending heavy tasks should wake Box now."""
        if not pending_heavy:
            return False, ""

        now_ts = float(self.time_fn()) if now is None else float(now)
        timestamps = [ts for ts in (_parse_task_timestamp(t) for t in pending_heavy) if ts is not None]
        oldest_age = max(0.0, now_ts - min(timestamps)) if timestamps else 0.0

        has_backfill = any(_is_backfill_task(t) for t in pending_heavy)
        total_bytes = sum(int(t.get("estimated_bytes", 0) or 0) for t in pending_heavy)
        size_limit_bytes = int(self.cfg.heavy_size_mb_threshold) * 1024 * 1024
        is_large = (
            has_backfill
            or len(pending_heavy) >= int(self.cfg.heavy_count_threshold)
            or total_bytes > size_limit_bytes
        )

        if is_large:
            if sync_round_just_finished:
                return True, "large_batch_round_end"
            if oldest_age >= float(self.cfg.heavy_batch_short_wait_sec):
                return True, "large_batch_short_wait"
            return False, ""

        if sync_round_just_finished:
            return True, "scattered_round_end"
        if oldest_age >= float(self.cfg.heavy_batch_max_wait_sec):
            return True, "scattered_max_wait"
        return False, ""

    def run_incremental_sync(
        self,
        *,
        now: float | None = None,
        only_user: str | None = None,
    ) -> dict[str, Any]:
        """Probe enabled accounts incrementally (or enqueue backfill for new ones) and classify tasks."""
        if not self._sync_exec_lock.acquire(blocking=False):
            logger.info("Incremental sync already running; skipping duplicate invocation.")
            return {
                "skipped": True,
                "reason": "already_running",
            }

        now_ts = float(self.time_fn()) if now is None else float(now)
        marked_in_progress = False
        try:
            cooldown_raw = self.store.get_state("x_cooldown_until")
            if cooldown_raw and only_user is None:
                try:
                    if float(cooldown_raw) > now_ts:
                        return {
                            "skipped": True,
                            "reason": "x_cooldown",
                            "cooldown_until": float(cooldown_raw),
                        }
                except ValueError:
                    pass

            if only_user is None:
                self.store.set_state("sync_in_progress", "true")
                self.store.set_state("sync_started_at", str(now_ts))
                marked_in_progress = True

            if only_user:
                norm = only_user.strip().lstrip("@").lower()
                acct = self.store.get_account(norm)
                if acct is None:
                    acct = self.store.upsert_account(
                        norm,
                        protected=norm in self.cfg.protected_accounts,
                        enabled=True,
                        media_type=self.cfg.default_media_type,
                        max_duration=self.cfg.default_max_duration,
                    )
                accounts = [acct]
            else:
                accounts = self.store.list_accounts(enabled_only=True)

            backfills_enqueued = 0
            light_enqueued = 0
            heavy_enqueued = 0
            accounts_synced = 0
            errors: list[str] = []
            auto_disabled_accounts: list[str] = []
            timed_out_accounts: list[str] = []
            rate_limited = False
            rate_limited_skipped = 0
            interrupted_by_stop = False

            probe_fn = None
            classify_fn = None
            cookies_file = self._materialize_cookies_safe()

            for idx, acct in enumerate(accounts):
                if only_user is None and self._sync_stop_event.is_set():
                    interrupted_by_stop = True
                    logger.info(
                        "Incremental sync interrupted by shutdown signal at account %d/%d",
                        idx,
                        len(accounts),
                    )
                    break

                username = str(acct["username"]).strip().lstrip("@").lower()
                if not bool(acct.get("backfill_completed", 0)):
                    tid = self.store.enqueue_backfill_task(
                        username,
                        payload={
                            "media_type": acct.get("media_type") or self.cfg.default_media_type,
                            "max_duration": int(acct.get("max_duration") or self.cfg.default_max_duration or 0),
                        },
                    )
                    self._ensure_backfill_heavy(tid)
                    backfills_enqueued += 1
                    accounts_synced += 1
                    continue

                if probe_fn is None:
                    probe_fn = self._get_probe_fn()
                if classify_fn is None:
                    classify_fn = self._get_classify_fn()

                try:
                    proxy_url = self.proxy_router.resolve_proxy(username)
                    completed_ids = self.store.get_completed_tweet_ids(username)
                    probed = probe_fn(
                        username,
                        self.cfg,
                        completed_tweet_ids=completed_ids,
                        proxy_url=proxy_url,
                        cookies_file=cookies_file,
                    )
                except Exception as exc:
                    if isinstance(exc, XdlError):
                        err_type = exc.error_type
                        err_msg = exc.message
                        retry_after = exc.retry_after_sec
                    else:
                        err_type, err_msg, retry_after = classify_download_error(
                            str(exc), used_proxy=self.proxy_router.is_protected(username)
                        )
                    safe_err_msg = redact_text(err_msg)
                    errors.append(f"@{username}: {safe_err_msg}")

                    if err_type == ErrorType.RATE_LIMIT_429:
                        cd_base = max(now_ts, float(self.time_fn()))
                        cooldown_sec = max(float(self.cfg.rate_limit_cooldown_sec), float(retry_after or 0))
                        self.store.set_state("x_cooldown_until", str(cd_base + cooldown_sec))
                        rate_limited = True
                        rate_limited_skipped = max(0, len(accounts) - idx - 1)
                        logger.warning(
                            "Incremental sync hit rate limit on @%s; pausing sync for %.0fs and skipping %d remaining accounts: %s",
                            username,
                            cooldown_sec,
                            rate_limited_skipped,
                            safe_err_msg,
                        )
                        break

                    if err_type == ErrorType.NETWORK_TIMEOUT:
                        timed_out_accounts.append(username)
                        logger.warning(
                            "Incremental probe timed out for @%s; skipping for this round: %s",
                            username,
                            safe_err_msg,
                        )
                        continue

                    if is_account_unavailable_error(err_type, safe_err_msg):
                        is_prot = bool(acct.get("protected")) or self.proxy_router.is_protected(username)
                        if is_prot:
                            self.store.record_account_probe_failure(
                                username,
                                error_type=err_type,
                                error_message=safe_err_msg,
                                threshold=int(self.cfg.account_disable_threshold),
                                is_protected=True,
                            )
                            logger.info(
                                "Protected account @%s probe returned %s (%s); keeping enabled (exempt from auto-disable)",
                                username,
                                err_type.value,
                                safe_err_msg,
                            )
                        else:
                            rec = self.store.record_account_probe_failure(
                                username,
                                error_type=err_type,
                                error_message=safe_err_msg,
                                threshold=int(self.cfg.account_disable_threshold),
                                is_protected=False,
                            )
                            if rec["auto_disabled"]:
                                auto_disabled_accounts.append(username)
                                logger.warning(
                                    "Auto-disabled account @%s after %d consecutive unavailable probe failures (%s): %s",
                                    username,
                                    rec["consecutive_probe_failures"],
                                    err_type.value,
                                    safe_err_msg,
                                )
                            else:
                                logger.warning(
                                    "Unavailable probe failure for @%s (%d/%d): %s",
                                    username,
                                    rec["consecutive_probe_failures"],
                                    int(self.cfg.account_disable_threshold),
                                    safe_err_msg,
                                )
                        continue

                    logger.warning("Incremental probe failed for @%s: %s", username, safe_err_msg)
                    continue

                accounts_synced += 1
                if not probed:
                    self.store.update_account_sync_marker(username)
                    continue

                classification = classify_fn(probed, self.cfg, is_new_account_backfill=False)
                tier_val = str(getattr(classification.tier, "value", classification.tier)).strip().lower()
                batch_is_heavy = tier_val == "heavy"
                reasons_str = ", ".join(str(r) for r in (getattr(classification, "reasons", None) or []))

                total_tweets = len(probed)
                total_bytes = int(getattr(classification, "total_bytes", 0) or 0)
                size_limit_bytes = int(self.cfg.heavy_size_mb_threshold) * 1024 * 1024
                split_4k_only = (
                    batch_is_heavy
                    and bool(getattr(classification, "has_4k", False))
                    and total_tweets < int(self.cfg.heavy_count_threshold)
                    and total_bytes <= size_limit_bytes
                    and any(bool(getattr(pt, "is_4k", False)) for pt in probed)
                )

                max_tid: str | None = None
                for pt in probed:
                    tid_str = str(getattr(pt, "tweet_id", "")).strip()
                    if not tid_str:
                        continue
                    if max_tid is None or tid_str > max_tid:
                        max_tid = tid_str

                    pt_is_4k = bool(getattr(pt, "is_4k", False))
                    is_heavy = pt_is_4k if split_4k_only else batch_is_heavy

                    enqueued_id = self.store.enqueue_tweet_task(
                        username,
                        tid_str,
                        tweet_url=str(getattr(pt, "tweet_url", "") or f"https://x.com/{username}/status/{tid_str}"),
                        tweet_created_at=str(getattr(pt, "tweet_date", "") or ""),
                        is_heavy=is_heavy,
                        heavy_reason=reasons_str if is_heavy else "",
                        estimated_bytes=int(getattr(pt, "estimated_bytes", 0) or 0),
                        media_count=len(getattr(pt, "media", None) or []),
                        max_width=int(getattr(pt, "max_width", 0) or 0),
                        max_height=int(getattr(pt, "max_height", 0) or 0),
                        max_retries=int(self.cfg.max_retries),
                        payload={
                            "media_type": acct.get("media_type") or self.cfg.default_media_type,
                            "max_duration": int(acct.get("max_duration") or self.cfg.default_max_duration or 0),
                        },
                    )
                    if enqueued_id is not None:
                        if is_heavy:
                            heavy_enqueued += 1
                        else:
                            light_enqueued += 1

                self.store.update_account_sync_marker(username, last_tweet_id=max_tid)

            next_sync: float | None = None
            if only_user is None and not interrupted_by_stop:
                next_sync = now_ts + float(self.cfg.sync_interval_hours) * 3600.0
                self.store.set_state("last_incremental_sync_at", str(now_ts))
                self.store.set_state("next_incremental_sync_at", str(next_sync))

            return {
                "skipped": False,
                "interrupted": interrupted_by_stop,
                "accounts_synced": accounts_synced,
                "backfills_enqueued": backfills_enqueued,
                "light_enqueued": light_enqueued,
                "heavy_enqueued": heavy_enqueued,
                "errors": errors,
                "auto_disabled_accounts": auto_disabled_accounts,
                "timed_out_accounts": timed_out_accounts,
                "rate_limited": rate_limited,
                "rate_limited_skipped": rate_limited_skipped,
                "next_incremental_sync_at": next_sync,
            }
        finally:
            if marked_in_progress:
                try:
                    self.store.set_state("sync_in_progress", "false")
                    self.store.set_state("sync_finished_at", str(float(self.time_fn())))
                except sqlite3.ProgrammingError:
                    pass
            self._sync_exec_lock.release()

    def _has_disk_headroom(self) -> bool:
        temp_dir = self.cfg.temp_dir or (self.cfg.xdl_home / "tmp")
        temp_dir.mkdir(parents=True, exist_ok=True)
        free_bytes = shutil.disk_usage(temp_dir).free
        required_bytes = int(self.cfg.disk_min_free_mb) * 1024 * 1024
        if free_bytes < required_bytes:
            logger.warning(
                "Disk space low on %s: free=%d MB < required=%d MB; pausing light dispatch",
                temp_dir,
                free_bytes // (1024 * 1024),
                int(self.cfg.disk_min_free_mb),
            )
            return False
        return True

    def _run_one_light_task(
        self,
        task: dict[str, Any],
        *,
        now_ts: float,
        cookies_file: Path | None,
    ) -> bool:
        downloader = self._get_downloader()
        uploader = self._get_uploader(required=True)
        stage_dir: Path | None = None
        uploading = False
        used_proxy = False
        task_id = int(task["id"])
        username = str(task["username"])
        tweet_id = str(task["tweet_id"])
        payload = task.get("payload") or {}

        try:
            proxy_url = self.proxy_router.resolve_proxy(username)
            used_proxy = proxy_url is not None
            local_files, stage_dir = downloader.download_tweet(
                username=username,
                tweet_id=tweet_id,
                tweet_url=str(task.get("tweet_url") or f"https://x.com/{username}/status/{tweet_id}"),
                task_id=task_id,
                proxy_url=proxy_url,
                cookies_file=cookies_file,
                media_type=str(payload.get("media_type") or self.cfg.default_media_type),
                max_duration=int(
                    payload.get("max_duration")
                    if payload.get("max_duration") is not None
                    else self.cfg.default_max_duration
                ),
            )

            self.store.mark_task_uploading(task_id)
            uploading = True

            records = uploader.upload_and_verify(
                local_files,
                username=username,
                tweet_id=tweet_id,
                tweet_date=str(task.get("tweet_created_at") or ""),
            )
            primary_url, file_dicts, total_bytes = _validate_records(records)

            # Strict order: DB commit + legacy ledger sync BEFORE deleting local temp in finally
            worker_node = (self.cfg.node_role or "flexus").strip().lower() or "flexus"
            self.store.complete_tweet_task(
                task_id,
                drive_primary_url=primary_url,
                files=file_dicts,
                total_bytes=total_bytes,
                completed_by=worker_node,
            )
            uploader.sync_legacy_ledger(username, tweet_id, records)
            return True
        except Exception as exc:
            if isinstance(exc, XdlError):
                err_type = exc.error_type
                err_msg = redact_text(exc.message)
                retry_after = exc.retry_after_sec
                permanent = exc.permanent
            elif uploading:
                err_type, err_msg = classify_drive_error(str(exc))
                retry_after = None
                permanent = err_type in PERMANENT_ERROR_TYPES
            else:
                err_type, err_msg, retry_after = classify_download_error(str(exc), used_proxy=used_proxy)
                permanent = err_type in PERMANENT_ERROR_TYPES

            next_retry_count = int(task.get("retry_count", 0)) + 1
            backoff_sec = compute_backoff_seconds(
                err_type,
                next_retry_count,
                self.cfg,
                retry_after_sec=retry_after,
            )
            next_retry_at = now_ts + backoff_sec

            self.store.fail_task(
                task_id,
                error_type=err_type,
                error_message=err_msg,
                next_retry_at=next_retry_at,
                permanent=permanent,
            )
            if err_type == ErrorType.RATE_LIMIT_429:
                cd_until = now_ts + max(float(self.cfg.rate_limit_cooldown_sec), float(retry_after or 0))
                self.store.set_state("x_cooldown_until", str(cd_until))
            return False
        finally:
            self._cleanup_stage(downloader, stage_dir)

    def dispatch_light_tasks(self, *, now: float | None = None) -> int:
        """Run up to primary concurrency light tweet tasks locally."""
        now_ts = float(self.time_fn()) if now is None else float(now)

        cooldown_raw = self.store.get_state("x_cooldown_until")
        if cooldown_raw:
            try:
                if float(cooldown_raw) > now_ts:
                    return 0
            except ValueError:
                pass

        if not self._has_disk_headroom():
            return 0

        conc = self.cfg.primary_concurrency if self.cfg.primary_concurrency is not None else self.cfg.sg1_concurrency
        limit = max(1, int(conc or 1))
        worker_node = (self.cfg.node_role or "flexus").strip().lower() or "flexus"
        claimed: list[dict[str, Any]] = []
        for _ in range(limit):
            if self.cfg.altare_enabled:
                task = self.store.claim_next_light_task(
                    worker_node=worker_node,
                    include_backfill=False,
                    exclude_altare_pinned=True,
                    protected_accounts=self.cfg.protected_accounts,
                    account_node_map=self.cfg.account_node_map,
                    lease_sec=float(self.cfg.altare_lease_sec),
                    now=now_ts,
                    allow_flexus_only_heavy=(not self.cfg.box_enabled),
                    altare_batch_max_bytes=int(self.cfg.altare_batch_max_bytes),
                )
            else:
                task = self.store.claim_next_light_task(worker_node=worker_node, include_backfill=False)
            if task is None:
                break
            claimed.append(task)

        if not claimed:
            return 0

        cookies_file = self._materialize_cookies_safe()
        with ThreadPoolExecutor(max_workers=len(claimed)) as pool:
            futures = [
                pool.submit(self._run_one_light_task, task, now_ts=now_ts, cookies_file=cookies_file)
                for task in claimed
            ]
            for fut in as_completed(futures):
                try:
                    fut.result()
                except Exception as exc:
                    logger.error("Unhandled light worker exception: %s", redact_text(str(exc)))

        return len(claimed)

    def _sync_legacy_ledger_records(self, username: str, tweet_id: str, files: list[dict[str, Any]]) -> None:
        uploader = self._get_uploader(required=False)
        if uploader is None:
            return
        try:
            records = _to_uploaded_records(files)
            uploader.sync_legacy_ledger(username, tweet_id, records)
        except Exception as exc:
            logger.warning(
                "Legacy ledger sync failed for @%s/%s: %s",
                username,
                tweet_id,
                redact_text(str(exc)),
            )

    def probe_altare_health(self, *, now: float | None = None, force: bool = False) -> bool:
        """Probe Altare SSH connectivity (throttled to 60s unless force=True) and record state."""
        if not self.cfg.altare_enabled:
            return False

        now_ts = float(self.time_fn()) if now is None else float(now)
        if not force:
            last_ping_raw = self.store.get_state("altare_last_ping_at")
            if last_ping_raw:
                try:
                    if (now_ts - float(last_ping_raw)) < 60.0:
                        return (self.store.get_state("altare_status", "offline") or "offline") == "online"
                except ValueError:
                    pass

        self.store.set_state("altare_last_ping_at", str(now_ts))
        online = False
        err_msg = ""
        try:
            online = bool(self._get_altare_driver().ping())
            if not online:
                err_msg = "Altare SSH ping returned False"
        except Exception as exc:
            online = False
            err_msg = redact_text(str(exc))

        if online:
            self.store.set_state("altare_status", "online")
            self.store.set_state("altare_last_heartbeat_at", str(now_ts))
            self.store.set_state("altare_last_error", "")
        else:
            self.store.set_state("altare_status", "offline")
            if err_msg:
                self.store.set_state("altare_last_error", err_msg)
        return online

    def _has_altare_candidate_tasks(self, *, include_light_overflow: bool, now_ts: float) -> bool:
        if not hasattr(self.store, "_conn") or not hasattr(self.store, "_lock"):
            return True
        max_bytes_val = max(1, int(self.cfg.altare_batch_max_bytes))
        prot_set = {u.strip().lstrip("@").lower() for u in self.cfg.protected_accounts if u.strip().lstrip("@")}
        node_map = {
            k.strip().lstrip("@").lower(): str(v or "").strip().lower()
            for k, v in (self.cfg.account_node_map or {}).items()
            if k.strip().lstrip("@")
        }
        with self.store._lock:
            rows = self.store._conn.execute(
                """
                SELECT t.status, t.username, t.estimated_bytes,
                       COALESCE(a.protected, 0) AS acct_protected,
                       COALESCE(a.pinned_node, '') AS acct_pinned_node
                  FROM tasks t
                  LEFT JOIN accounts a ON a.username = t.username
                 WHERE t.status IN (?, ?)
                   AND t.task_kind = 'tweet'
                   AND (t.lease_until IS NULL OR t.lease_until < ?)
                """,
                (TaskStatus.PENDING_HEAVY.value, TaskStatus.PENDING_LIGHT.value, now_ts),
            ).fetchall()
        for row in rows:
            uname = str(row["username"] or "").strip().lstrip("@").lower()
            is_prot = bool(row["acct_protected"]) or (uname in prot_set)
            if is_prot:
                continue
            db_pin = str(row["acct_pinned_node"] or "").strip().lower()
            map_pin = node_map.get(uname, "")
            if db_pin == "flexus" or map_pin == "flexus":
                continue
            if row["status"] == TaskStatus.PENDING_LIGHT.value and not (
                include_light_overflow or db_pin == "altare" or map_pin == "altare"
            ):
                continue
            if max(0, int(row["estimated_bytes"] or 0)) > max_bytes_val:
                continue
            return True
        return False

    def dispatch_altare_batch_if_ready(
        self,
        *,
        now: float | None = None,
        force: bool = False,
    ) -> dict[str, Any] | None:
        """Claim and stream a heavy/overflow batch to Altare over SSH with live lease heartbeats."""
        if not self.cfg.altare_enabled:
            return None

        now_ts = float(self.time_fn()) if now is None else float(now)

        if not force:
            paused_raw = (self.store.get_state("altare_dispatch_paused", "") or "").strip().lower()
            if paused_raw in {"1", "true", "yes", "on"}:
                return None

            for cooldown_key in ("x_cooldown_until", "altare_disk_low_until"):
                raw_cd = self.store.get_state(cooldown_key)
                if raw_cd:
                    try:
                        if float(raw_cd) > now_ts:
                            return None
                    except ValueError:
                        pass

        include_light_overflow = (not self._has_disk_headroom()) or (
            self.store.count_pending_light_tweet_tasks() >= int(self.cfg.altare_light_overflow_threshold)
        )

        # Throttle idle/offline pings to 60s; if candidate tasks exist and Altare is not
        # recently known offline, ping directly before claiming to avoid claiming for a dead worker.
        if force:
            if not self.probe_altare_health(now=now_ts, force=True):
                return None
        else:
            has_candidates = self._has_altare_candidate_tasks(
                include_light_overflow=include_light_overflow,
                now_ts=now_ts,
            )
            if not has_candidates:
                self.probe_altare_health(now=now_ts, force=False)
                return None
            recently_offline = False
            if (self.store.get_state("altare_status", "") or "") == "offline":
                last_ping_raw = self.store.get_state("altare_last_ping_at")
                if last_ping_raw:
                    try:
                        recently_offline = (now_ts - float(last_ping_raw)) < 60.0
                    except ValueError:
                        recently_offline = False
            if recently_offline:
                return None
            if not self.probe_altare_health(now=now_ts, force=True):
                return None

        batch_id, claimed_tasks, skipped_oversized = self.store.claim_batch_for_altare(
            max_bytes=int(self.cfg.altare_batch_max_bytes),
            max_tasks=int(self.cfg.altare_batch_max_tasks),
            lease_sec=float(self.cfg.altare_lease_sec),
            include_light_overflow=include_light_overflow,
            protected_accounts=self.cfg.protected_accounts,
            account_node_map=self.cfg.account_node_map,
            now=now_ts,
        )
        for skipped in skipped_oversized:
            logger.warning(
                "Skipping oversized task %s (@%s, estimated_bytes=%s > altare_batch_max_bytes=%s); leaving for Flexus",
                skipped.get("id"),
                skipped.get("username"),
                skipped.get("estimated_bytes", 0),
                int(self.cfg.altare_batch_max_bytes),
            )

        if not claimed_tasks or batch_id is None:
            return None

        task_map: dict[int, dict[str, Any]] = {int(t["id"]): t for t in claimed_tasks}
        handled_task_ids: set[int] = set()
        manifest_tasks: list[dict[str, Any]] = []

        for row in claimed_tasks:
            kind = str(row.get("task_kind", "tweet")).strip().lower()
            payload = row.get("payload") or {}
            acct = self.store.get_account(row["username"]) or {}
            item: dict[str, Any] = {
                "task_id": int(row["id"]),
                "task_type": "account_backfill" if kind == "backfill" else "tweet",
                "username": row["username"],
                "tweet_id": row.get("tweet_id", ""),
                "tweet_url": row.get("tweet_url", ""),
                "tweet_created_at": row.get("tweet_created_at", ""),
                "use_proxy": False,
                "media_type": payload.get("media_type") or acct.get("media_type") or self.cfg.default_media_type,
                "max_duration": int(
                    payload.get("max_duration")
                    if payload.get("max_duration") is not None
                    else (acct.get("max_duration") or self.cfg.default_max_duration or 0)
                ),
                "estimated_bytes": int(row.get("estimated_bytes", 0) or 0),
            }
            manifest_tasks.append(item)

        manifest: dict[str, Any] = {
            "batch_id": batch_id,
            "tasks": manifest_tasks,
            "concurrency": int(self.cfg.altare_concurrency),
            "heartbeat_interval_sec": max(15, min(60, int(self.cfg.altare_lease_sec // 3))),
        }

        completed_tweets_count = 0
        failed_tweets_count = 0
        event_lock = threading.Lock()

        def on_event(event: dict[str, Any]) -> None:
            nonlocal completed_tweets_count, failed_tweets_count
            etype = str(event.get("type", "")).strip()
            with event_lock:
                event_now = float(self.time_fn())
                self.store.refresh_batch_lease(
                    batch_id,
                    lease_sec=float(self.cfg.altare_lease_sec),
                    now=event_now,
                )
                self.store.set_state("altare_last_heartbeat_at", str(event_now))
                self.store.set_state("altare_status", "online")

                if etype == "heartbeat":
                    return

                if etype == "tweet_completed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    username = str(event.get("username", "")).strip().lstrip("@").lower()
                    tweet_id = str(event.get("tweet_id", "")).strip()
                    drive_primary_url = str(event.get("drive_primary_url", "")).strip()
                    files = list(event.get("files") or [])
                    total_bytes = int(event.get("total_bytes", 0) or 0)

                    if tid_int is not None and tid_int in task_map and task_map[tid_int].get("task_kind") == "tweet":
                        target_task_id: int | None = tid_int
                        handled_task_ids.add(tid_int)
                    else:
                        target_task_id = self.store.enqueue_tweet_task(
                            username,
                            tweet_id,
                            tweet_url=str(event.get("tweet_url", "")),
                            tweet_created_at=str(event.get("tweet_created_at", "")),
                            is_heavy=True,
                            heavy_reason="altare_backfill",
                            estimated_bytes=total_bytes,
                            max_retries=int(self.cfg.max_retries),
                        )

                    if target_task_id is not None:
                        newly_completed = self.store.complete_tweet_task(
                            target_task_id,
                            drive_primary_url=drive_primary_url,
                            files=files,
                            total_bytes=total_bytes,
                            completed_by="altare",
                        )
                        if newly_completed:
                            self._sync_legacy_ledger_records(username, tweet_id, files)
                            completed_tweets_count += 1

                elif etype == "tweet_failed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    err_raw = str(event.get("error_type", ErrorType.UNKNOWN.value))
                    try:
                        err_type = ErrorType(err_raw)
                    except ValueError:
                        err_type = ErrorType.UNKNOWN
                    err_msg = redact_text(str(event.get("error_message", "")))
                    retry_after = event.get("retry_after_sec")
                    permanent = bool(event.get("permanent", False))

                    if tid_int is not None and tid_int in task_map and task_map[tid_int].get("task_kind") == "tweet":
                        if tid_int in handled_task_ids:
                            return
                        handled_task_ids.add(tid_int)
                        target_task_id = tid_int
                        retry_count = int(task_map[tid_int].get("retry_count", 0)) + 1
                        username = str(task_map[tid_int].get("username", "")).strip().lstrip("@").lower()
                        tweet_id = str(task_map[tid_int].get("tweet_id", "")).strip()
                    else:
                        username = str(event.get("username", "")).strip().lstrip("@").lower()
                        tweet_id = str(event.get("tweet_id", "")).strip()
                        if username and tweet_id:
                            target_task_id = self.store.enqueue_tweet_task(
                                username,
                                tweet_id,
                                tweet_url=str(event.get("tweet_url", "")),
                                is_heavy=True,
                                heavy_reason="altare_backfill",
                                max_retries=int(self.cfg.max_retries),
                            )
                        elif tid_int is not None and tid_int in task_map:
                            if tid_int in handled_task_ids:
                                return
                            handled_task_ids.add(tid_int)
                            target_task_id = tid_int
                        else:
                            target_task_id = None
                        retry_count = 1

                    if err_type == ErrorType.DISK_LOW:
                        permanent = False
                        logger.warning(
                            "Altare worker disk low on task %s (@%s, tweet_id=%s): %s",
                            target_task_id,
                            username,
                            tweet_id,
                            err_msg,
                        )
                        if event.get("skipped") or event.get("reassign"):
                            self.store.set_state("altare_disk_low_until", str(event_now + 60.0))

                    if target_task_id is not None:
                        backoff_sec = compute_backoff_seconds(
                            err_type,
                            retry_count,
                            self.cfg,
                            retry_after_sec=retry_after,
                        )
                        fail_status = self.store.fail_task(
                            target_task_id,
                            error_type=err_type,
                            error_message=err_msg,
                            next_retry_at=event_now + backoff_sec,
                            permanent=permanent,
                        )
                        if fail_status != TaskStatus.COMPLETED:
                            failed_tweets_count += 1

                    if err_type == ErrorType.RATE_LIMIT_429:
                        cd = event_now + max(float(self.cfg.rate_limit_cooldown_sec), float(retry_after or 0))
                        self.store.set_state("x_cooldown_until", str(cd))

                elif etype == "backfill_completed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    if tid_int is not None and tid_int in task_map and tid_int not in handled_task_ids:
                        handled_task_ids.add(tid_int)
                        self.store.complete_backfill_task(
                            tid_int,
                            last_tweet_id=event.get("last_tweet_id"),
                            mark_completed=bool(event.get("mark_completed", True)),
                        )

                elif etype == "backfill_failed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    if tid_int is not None and tid_int in task_map and tid_int not in handled_task_ids:
                        handled_task_ids.add(tid_int)
                        err_raw = str(event.get("error_type", ErrorType.UNKNOWN.value))
                        try:
                            err_type = ErrorType(err_raw)
                        except ValueError:
                            err_type = ErrorType.UNKNOWN
                        retry_count = int(task_map[tid_int].get("retry_count", 0)) + 1
                        retry_after = event.get("retry_after_sec")
                        backoff_sec = compute_backoff_seconds(
                            err_type,
                            retry_count,
                            self.cfg,
                            retry_after_sec=retry_after,
                        )
                        self.store.fail_task(
                            tid_int,
                            error_type=err_type,
                            error_message=redact_text(str(event.get("error_message", ""))),
                            next_retry_at=event_now + backoff_sec,
                            permanent=bool(event.get("permanent", False)),
                        )

        batch_ok = True
        batch_error = ""
        exit_code: int | None = None
        driver = self._get_altare_driver()
        try:
            exit_code = driver.exec_batch(
                manifest,
                on_event,
                int(self.cfg.altare_batch_timeout_sec),
            )
            if exit_code == 255:
                batch_ok = False
                batch_error = "Altare SSH disconnected (exit code 255)"
            elif exit_code not in (0, 2):
                batch_ok = False
                batch_error = f"Altare worker exited with unexpected code {exit_code}"
        except Exception as exc:
            batch_ok = False
            batch_error = redact_text(str(exc))
            logger.error("Altare batch %s failed: %s", batch_id, batch_error)

        unhandled_ids = [tid for tid in task_map if tid not in handled_task_ids]

        if not batch_ok:
            self.store.set_state("altare_status", "offline")
            self.store.set_state("altare_last_error", batch_error)
            if hasattr(self.store, "_conn") and hasattr(self.store, "_lock"):
                with self.store._lock:
                    with self.store._conn:
                        self.store._conn.execute(
                            "UPDATE batches SET status = 'INTERRUPTED' WHERE batch_id = ?",
                            (batch_id,),
                        )
        else:
            self.store.set_state("altare_status", "online")
            self.store.set_state("altare_last_error", "")
            end_now = float(self.time_fn())
            for tid in unhandled_ids:
                retry_count = int(task_map[tid].get("retry_count", 0)) + 1
                backoff_sec = compute_backoff_seconds(ErrorType.UNKNOWN, retry_count, self.cfg)
                self.store.fail_task(
                    tid,
                    error_type=ErrorType.UNKNOWN,
                    error_message="Altare batch exited cleanly without task result",
                    next_retry_at=end_now + backoff_sec,
                    permanent=False,
                )
            if hasattr(self.store, "_conn") and hasattr(self.store, "_lock"):
                final_batch_status = "COMPLETED" if not unhandled_ids else "PARTIAL"
                now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                with self.store._lock:
                    with self.store._conn:
                        self.store._conn.execute(
                            "UPDATE batches SET status = ?, completed_at = ? WHERE batch_id = ?",
                            (final_batch_status, now_iso, batch_id),
                        )

        return {
            "batch_id": batch_id,
            "ok": batch_ok,
            "error": batch_error,
            "dispatched": len(claimed_tasks),
            "completed_tweets": completed_tweets_count,
            "failed_tweets": failed_tweets_count,
            "unhandled": len(unhandled_ids),
            "skipped_oversized": len(skipped_oversized),
            "exit_code": exit_code,
        }

    def dispatch_heavy_batch_if_ready(
        self,
        *,
        now: float | None = None,
        force: bool = False,
        sync_round_just_finished: bool = False,
    ) -> dict[str, Any] | None:
        """Flush PENDING_HEAVY tasks to Box if batching window allows (or forced)."""
        if not self.cfg.box_enabled:
            return None

        now_ts = float(self.time_fn()) if now is None else float(now)
        pending = self.store.get_pending_heavy_tasks()
        if not pending:
            return None

        if not force:
            should_flush, reason = self.should_flush_heavy_batch(
                pending,
                now=now_ts,
                sync_round_just_finished=sync_round_just_finished,
            )
            if not should_flush:
                return None
        else:
            reason = "forced"

        batch_id, claimed_tasks = self.store.claim_heavy_batch_for_box(
            max_count=max(50, len(pending)),
            worker_node=f"box:{self.cfg.box_name}",
        )
        if not claimed_tasks or batch_id is None:
            return None

        task_map: dict[int, dict[str, Any]] = {int(t["id"]): t for t in claimed_tasks}
        handled_task_ids: set[int] = set()
        manifest_tasks: list[dict[str, Any]] = []

        for row in claimed_tasks:
            kind = str(row.get("task_kind", "tweet")).strip().lower()
            payload = row.get("payload") or {}
            acct = self.store.get_account(row["username"]) or {}
            item: dict[str, Any] = {
                "task_id": int(row["id"]),
                "task_type": "account_backfill" if kind == "backfill" else "tweet",
                "username": row["username"],
                "tweet_id": row.get("tweet_id", ""),
                "tweet_url": row.get("tweet_url", ""),
                "tweet_created_at": row.get("tweet_created_at", ""),
                "use_proxy": self.proxy_router.is_protected(row["username"]),
                "media_type": payload.get("media_type") or acct.get("media_type") or self.cfg.default_media_type,
                "max_duration": int(
                    payload.get("max_duration")
                    if payload.get("max_duration") is not None
                    else (acct.get("max_duration") or self.cfg.default_max_duration or 0)
                ),
                "estimated_bytes": int(row.get("estimated_bytes", 0) or 0),
            }
            if kind == "backfill":
                item["completed_tweet_ids"] = sorted(self.store.get_completed_tweet_ids(row["username"]))
                item["limit"] = int(payload.get("limit", 0) or 0)
            manifest_tasks.append(item)

        completed_tweets_count = 0
        failed_tweets_count = 0
        event_lock = threading.Lock()

        def on_event(event: dict[str, Any]) -> None:
            nonlocal completed_tweets_count, failed_tweets_count
            etype = str(event.get("type", "")).strip()
            with event_lock:
                if etype == "tweet_completed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    username = str(event.get("username", "")).strip().lstrip("@").lower()
                    tweet_id = str(event.get("tweet_id", "")).strip()
                    drive_primary_url = str(event.get("drive_primary_url", "")).strip()
                    files = list(event.get("files") or [])
                    total_bytes = int(event.get("total_bytes", 0) or 0)

                    if tid_int is not None and tid_int in task_map and task_map[tid_int].get("task_kind") == "tweet":
                        target_task_id: int | None = tid_int
                        handled_task_ids.add(tid_int)
                    else:
                        target_task_id = self.store.enqueue_tweet_task(
                            username,
                            tweet_id,
                            tweet_url=str(event.get("tweet_url", "")),
                            tweet_created_at=str(event.get("tweet_created_at", "")),
                            is_heavy=True,
                            heavy_reason="account_backfill",
                            estimated_bytes=total_bytes,
                            max_retries=int(self.cfg.max_retries),
                        )

                    if target_task_id is not None:
                        self.store.complete_tweet_task(
                            target_task_id,
                            drive_primary_url=drive_primary_url,
                            files=files,
                            total_bytes=total_bytes,
                            completed_by=f"box:{self.cfg.box_name}",
                        )
                        self._sync_legacy_ledger_records(username, tweet_id, files)
                        completed_tweets_count += 1

                elif etype == "tweet_failed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    err_raw = str(event.get("error_type", ErrorType.UNKNOWN.value))
                    try:
                        err_type = ErrorType(err_raw)
                    except ValueError:
                        err_type = ErrorType.UNKNOWN
                    err_msg = redact_text(str(event.get("error_message", "")))
                    retry_after = event.get("retry_after_sec")
                    permanent = bool(event.get("permanent", False))

                    if tid_int is not None and tid_int in task_map and task_map[tid_int].get("task_kind") == "tweet":
                        target_task_id = tid_int
                        handled_task_ids.add(tid_int)
                        retry_count = int(task_map[tid_int].get("retry_count", 0)) + 1
                    else:
                        username = str(event.get("username", "")).strip().lstrip("@").lower()
                        tweet_id = str(event.get("tweet_id", "")).strip()
                        if username and tweet_id:
                            target_task_id = self.store.enqueue_tweet_task(
                                username,
                                tweet_id,
                                tweet_url=str(event.get("tweet_url", "")),
                                is_heavy=True,
                                heavy_reason="account_backfill",
                                max_retries=int(self.cfg.max_retries),
                            )
                        else:
                            target_task_id = tid_int if (tid_int is not None and tid_int in task_map) else None
                            if target_task_id is not None:
                                handled_task_ids.add(target_task_id)
                        retry_count = 1

                    if target_task_id is not None:
                        backoff_sec = compute_backoff_seconds(
                            err_type,
                            retry_count,
                            self.cfg,
                            retry_after_sec=retry_after,
                        )
                        self.store.fail_task(
                            target_task_id,
                            error_type=err_type,
                            error_message=err_msg,
                            next_retry_at=now_ts + backoff_sec,
                            permanent=permanent,
                        )
                        failed_tweets_count += 1

                    if err_type == ErrorType.RATE_LIMIT_429:
                        cd = now_ts + max(float(self.cfg.rate_limit_cooldown_sec), float(retry_after or 0))
                        self.store.set_state("x_cooldown_until", str(cd))

                elif etype == "backfill_completed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    if tid_int is not None and tid_int in task_map:
                        handled_task_ids.add(tid_int)
                        self.store.complete_backfill_task(
                            tid_int,
                            last_tweet_id=event.get("last_tweet_id"),
                            mark_completed=bool(event.get("mark_completed", True)),
                        )

                elif etype == "backfill_failed":
                    raw_tid = event.get("task_id")
                    tid_int = int(raw_tid) if raw_tid is not None else None
                    if tid_int is not None and tid_int in task_map:
                        handled_task_ids.add(tid_int)
                        err_raw = str(event.get("error_type", ErrorType.UNKNOWN.value))
                        try:
                            err_type = ErrorType(err_raw)
                        except ValueError:
                            err_type = ErrorType.UNKNOWN
                        retry_count = int(task_map[tid_int].get("retry_count", 0)) + 1
                        retry_after = event.get("retry_after_sec")
                        backoff_sec = compute_backoff_seconds(
                            err_type,
                            retry_count,
                            self.cfg,
                            retry_after_sec=retry_after,
                        )
                        self.store.fail_task(
                            tid_int,
                            error_type=err_type,
                            error_message=redact_text(str(event.get("error_message", ""))),
                            next_retry_at=now_ts + backoff_sec,
                            permanent=bool(event.get("permanent", False)),
                        )

        batch_ok = True
        batch_error = ""
        batch_result: dict[str, Any] = {}
        try:
            batch_result = self.box_controller.run_heavy_batch(
                manifest_tasks,
                on_event,
                batch_id=batch_id,
            )
        except Exception as exc:
            batch_ok = False
            batch_error = redact_text(str(exc))
            logger.error("Heavy batch %s failed: %s", batch_id, batch_error)

        requeued = 0
        for tid in task_map:
            if tid not in handled_task_ids:
                self.store.requeue_task_to_heavy(tid)
                requeued += 1

        if hasattr(self.store, "_conn") and hasattr(self.store, "_lock"):
            final_batch_status = "COMPLETED" if (batch_ok and requeued == 0) else "PARTIAL"
            now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
            with self.store._lock:
                with self.store._conn:
                    self.store._conn.execute(
                        "UPDATE batches SET status = ?, completed_at = ? WHERE batch_id = ?",
                        (final_batch_status, now_iso, batch_id),
                    )

        return {
            "batch_id": batch_id,
            "reason": reason,
            "ok": batch_ok,
            "error": batch_error,
            "dispatched": len(claimed_tasks),
            "completed_tweets": completed_tweets_count,
            "failed_tweets": failed_tweets_count,
            "requeued": requeued,
            "exit_code": batch_result.get("exit_code"),
        }

    def run_tick(self, *, now: float | None = None, async_sync: bool = True) -> dict[str, Any]:
        """Execute a single scheduler tick: lease reclaim, retries, non-blocking sync, Altare, light pool, Box, keepalive."""
        now_ts = float(self.time_fn()) if now is None else float(now)
        self.store.set_state("flexus_last_heartbeat_at", str(now_ts))

        reclaimed_leases = self.store.reclaim_expired_leases(now=now_ts, cfg=self.cfg)
        promoted = self.store.promote_due_retries(now=now_ts)

        sync_result: dict[str, Any] | None = None
        sync_round_just_finished = False
        with self._sync_state_lock:
            if self._pending_sync_result is not None:
                sync_result = self._pending_sync_result
                self._pending_sync_result = None
                sync_round_just_finished = not bool(sync_result.get("skipped"))

        next_sync_raw = self.store.get_state("next_incremental_sync_at")
        sync_due = True
        if next_sync_raw:
            try:
                sync_due = float(next_sync_raw) <= now_ts
            except ValueError:
                sync_due = True

        in_cooldown = False
        cooldown_until = 0.0
        cooldown_raw = self.store.get_state("x_cooldown_until")
        if cooldown_raw:
            try:
                cooldown_until = float(cooldown_raw)
                in_cooldown = cooldown_until > now_ts
            except ValueError:
                in_cooldown = False

        sync_started = False
        if sync_due and not self.is_sync_running():
            if in_cooldown:
                if sync_result is None:
                    sync_result = {
                        "skipped": True,
                        "reason": "x_cooldown",
                        "cooldown_until": cooldown_until,
                    }
            elif async_sync:
                sync_started = self._start_incremental_sync_async(now=now_ts)
            else:
                sync_result = self.run_incremental_sync(now=now_ts)
                sync_round_just_finished = not bool(sync_result.get("skipped"))

        altare_result: dict[str, Any] | None = None
        if self.cfg.altare_enabled:
            altare_result = self.dispatch_altare_batch_if_ready(now=now_ts)

        light_dispatched = self.dispatch_light_tasks(now=now_ts)
        heavy_result = self.dispatch_heavy_batch_if_ready(
            now=now_ts,
            sync_round_just_finished=sync_round_just_finished,
        )
        keepalive_result = self.box_controller.check_and_run_keepalive(now=now_ts)

        return {
            "now": now_ts,
            "reclaimed_leases": reclaimed_leases,
            "promoted_retries": promoted,
            "sync_result": sync_result,
            "sync_started": sync_started,
            "sync_running": self.is_sync_running(),
            "altare_result": altare_result,
            "light_dispatched": light_dispatched,
            "heavy_result": heavy_result,
            "keepalive_result": keepalive_result,
        }

    def run_forever(self, *, poll_interval_sec: float = 15.0) -> None:
        """Run startup recovery and loop ticks until SIGTERM or SIGINT."""
        stop_event = threading.Event()
        self._sync_stop_event.clear()

        def _handle_stop(signum: int, _frame: Any) -> None:
            logger.info("Received signal %s; stopping scheduler...", signum)
            stop_event.set()
            self._sync_stop_event.set()

        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, _handle_stop)
            signal.signal(signal.SIGINT, _handle_stop)

        self.startup_recover()
        try:
            while not stop_event.is_set():
                try:
                    self.run_tick()
                except Exception as exc:
                    logger.error("Scheduler tick error: %s", redact_text(str(exc)), exc_info=True)
                stop_event.wait(max(0.5, float(poll_interval_sec)))
        finally:
            self._sync_stop_event.set()
            self.wait_for_sync(timeout=5.0)
            try:
                self.box_controller.ensure_orphan_asleep()
            except Exception as exc:
                logger.error("Final orphan Box sleep check failed: %s", redact_text(str(exc)))


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m xdl.scheduler", description="X_Download primary scheduler")
    parser.add_argument("--env", type=str, default=None, help="Optional .env path")
    parser.add_argument("--once", action="store_true", help="Run startup_recover + a single tick and exit")
    parser.add_argument("--poll-interval", type=float, default=15.0, help="Loop sleep interval in seconds")
    args = parser.parse_args(argv)

    cfg = load_config(env_path=args.env)
    setup_logging(cfg, component=f"{cfg.node_role or 'flexus'}-scheduler")
    scheduler = Scheduler(cfg)
    try:
        if args.once:
            scheduler.startup_recover()
            scheduler.run_tick(async_sync=False)
        else:
            scheduler.run_forever(poll_interval_sec=args.poll_interval)
    finally:
        scheduler.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
