"""Primary scheduler: 6h incremental sync, light worker pool, heavy batching, and Box lifecycle."""

from __future__ import annotations

import logging
import shutil
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from xdl.box_controller import BoxController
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
        self._probe_fn = probe_fn
        self._classify_fn = classify_fn
        self.time_fn = time_fn
        self.sleep_fn = sleep_fn
        self.box_controller = box_controller or BoxController(
            cfg,
            self.store,
            sleep_fn=sleep_fn,
            time_fn=time_fn,
        )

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
                enabled=True,
                media_type=self.cfg.default_media_type,
                max_duration=self.cfg.default_max_duration,
            )
            synced_accounts += 1

        for prot_user in self.cfg.protected_accounts:
            existing = self.store.get_account(prot_user)
            if existing is not None and not bool(existing.get("protected")):
                self.store.upsert_account(prot_user, protected=True)

        recovered = self.store.recover_interrupted_state()
        self._sweep_temp_dir()
        orphan_slept = self.box_controller.ensure_orphan_asleep()

        logger.info(
            "Startup recovery complete: synced_accounts=%d, recovered=%s, orphan_box_slept=%s",
            synced_accounts,
            recovered,
            orphan_slept,
        )
        return {
            "synced_accounts": synced_accounts,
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
        now_ts = float(self.time_fn()) if now is None else float(now)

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

        probe_fn = None
        classify_fn = None
        cookies_file = materialize_cookies_file(self.cfg)

        for acct in accounts:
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
                errors.append(f"@{username}: {redact_text(err_msg)}")
                logger.warning("Incremental probe failed for @%s: %s", username, redact_text(err_msg))
                if err_type == ErrorType.RATE_LIMIT_429:
                    cd = now_ts + max(float(self.cfg.rate_limit_cooldown_sec), float(retry_after or 0))
                    self.store.set_state("x_cooldown_until", str(cd))
                    break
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
        if only_user is None:
            next_sync = now_ts + float(self.cfg.sync_interval_hours) * 3600.0
            self.store.set_state("last_incremental_sync_at", str(now_ts))
            self.store.set_state("next_incremental_sync_at", str(next_sync))

        return {
            "skipped": False,
            "accounts_synced": accounts_synced,
            "backfills_enqueued": backfills_enqueued,
            "light_enqueued": light_enqueued,
            "heavy_enqueued": heavy_enqueued,
            "errors": errors,
            "next_incremental_sync_at": next_sync,
        }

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
            task = self.store.claim_next_light_task(worker_node=worker_node, include_backfill=False)
            if task is None:
                break
            claimed.append(task)

        if not claimed:
            return 0

        cookies_file = materialize_cookies_file(self.cfg)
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

    def run_tick(self, *, now: float | None = None) -> dict[str, Any]:
        """Execute a single scheduler tick: retries, due incremental sync, light pool, heavy batch, keepalive."""
        now_ts = float(self.time_fn()) if now is None else float(now)

        promoted = self.store.promote_due_retries(now=now_ts)

        next_sync_raw = self.store.get_state("next_incremental_sync_at")
        sync_due = True
        if next_sync_raw:
            try:
                sync_due = float(next_sync_raw) <= now_ts
            except ValueError:
                sync_due = True

        sync_result: dict[str, Any] | None = None
        sync_round_just_finished = False
        if sync_due:
            sync_result = self.run_incremental_sync(now=now_ts)
            sync_round_just_finished = not bool(sync_result.get("skipped"))

        light_dispatched = self.dispatch_light_tasks(now=now_ts)
        heavy_result = self.dispatch_heavy_batch_if_ready(
            now=now_ts,
            sync_round_just_finished=sync_round_just_finished,
        )
        keepalive_result = self.box_controller.check_and_run_keepalive(now=now_ts)

        return {
            "now": now_ts,
            "promoted_retries": promoted,
            "sync_result": sync_result,
            "light_dispatched": light_dispatched,
            "heavy_result": heavy_result,
            "keepalive_result": keepalive_result,
        }

    def run_forever(self, *, poll_interval_sec: float = 15.0) -> None:
        """Run startup recovery and loop ticks until SIGTERM or SIGINT."""
        stop_event = threading.Event()

        def _handle_stop(signum: int, _frame: Any) -> None:
            logger.info("Received signal %s; stopping scheduler...", signum)
            stop_event.set()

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
            scheduler.run_tick()
        else:
            scheduler.run_forever(poll_interval_sec=args.poll_interval)
    finally:
        scheduler.store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
