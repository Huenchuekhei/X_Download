"""One-shot Box worker entrypoint reading a JSON batch manifest and streaming NDJSON events."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from xdl.config import AppConfig, load_config, materialize_cookies_file
from xdl.errors import (
    DriveUploadError,
    ErrorType,
    PERMANENT_ERROR_TYPES,
    XdlError,
    classify_download_error,
    classify_drive_error,
    is_disk_full_error,
)
from xdl.logging_setup import setup_logging
from xdl.proxy_router import ProxyRouter
from xdl.redact import redact_text

logger = logging.getLogger("xdl.worker")


def _cleanup_stage(downloader: Any, stage_dir: Path | None) -> None:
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


def _validate_uploaded_records(records: list[Any]) -> tuple[str, list[dict[str, Any]], int]:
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

    primary_url = str(file_dicts[0]["web_view_link"]).strip()
    return primary_url, file_dicts, total_bytes


def _check_worker_disk_headroom(cfg: AppConfig) -> tuple[bool, int]:
    """Check whether worker temp_dir satisfies cfg.disk_min_free_mb."""
    from xdl.downloader import check_disk_headroom

    temp_dir = Path(cfg.temp_dir) if cfg.temp_dir else (Path(cfg.xdl_home) / "tmp")
    return check_disk_headroom(temp_dir, cfg.disk_min_free_mb)


def _classify_exception(
    exc: Exception,
    *,
    uploading: bool,
    used_proxy: bool,
) -> tuple[ErrorType, str, int | None, bool]:
    if isinstance(exc, XdlError):
        return exc.error_type, redact_text(exc.message), exc.retry_after_sec, exc.permanent
    if is_disk_full_error(exc):
        return (
            ErrorType.DISK_LOW,
            redact_text(str(exc) or "Insufficient disk space (ENOSPC)"),
            None,
            False,
        )
    raw = str(exc)
    if uploading:
        err_type, summary = classify_drive_error(raw)
        return err_type, summary, None, err_type in PERMANENT_ERROR_TYPES
    err_type, summary, retry_after = classify_download_error(raw, used_proxy=used_proxy)
    return err_type, summary, retry_after, err_type in PERMANENT_ERROR_TYPES


def _process_single_tweet(
    *,
    batch_id: str,
    task_id: Any,
    username: str,
    tweet_id: str,
    tweet_url: str,
    tweet_date: str,
    proxy_url: str | None,
    cookies_file: Path | None,
    media_type: str,
    max_duration: int,
    downloader: Any,
    uploader: Any,
    emit: Callable[[dict[str, Any]], None],
    cfg: AppConfig | None = None,
) -> bool:
    if cfg is not None:
        ok_disk, free_mb = _check_worker_disk_headroom(cfg)
        if not ok_disk:
            msg = redact_text(
                f"Insufficient disk headroom on worker: {free_mb} MiB free < required {int(cfg.disk_min_free_mb)} MiB"
            )
            emit(
                {
                    "type": "tweet_failed",
                    "batch_id": batch_id,
                    "task_id": task_id,
                    "tweet_id": tweet_id,
                    "username": username,
                    "tweet_url": tweet_url,
                    "error_type": ErrorType.DISK_LOW.value,
                    "error_message": msg,
                    "retry_after_sec": None,
                    "permanent": False,
                    "skipped": True,
                    "reassign": True,
                }
            )
            return False

    stage_dir: Path | None = None
    uploading = False
    used_proxy = proxy_url is not None
    try:
        local_files, stage_dir = downloader.download_tweet(
            username=username,
            tweet_id=tweet_id,
            tweet_url=tweet_url,
            task_id=task_id,
            proxy_url=proxy_url,
            cookies_file=cookies_file,
            media_type=media_type,
            max_duration=max_duration,
        )
        uploading = True
        records = uploader.upload_and_verify(
            local_files,
            username=username,
            tweet_id=tweet_id,
            tweet_date=tweet_date,
        )
        primary_url, file_dicts, total_bytes = _validate_uploaded_records(records)
        emit(
            {
                "type": "tweet_completed",
                "batch_id": batch_id,
                "task_id": task_id,
                "tweet_id": tweet_id,
                "username": username,
                "tweet_url": tweet_url,
                "tweet_created_at": tweet_date,
                "drive_primary_url": primary_url,
                "files": file_dicts,
                "total_bytes": total_bytes,
            }
        )
        return True
    except Exception as exc:
        err_type, err_msg, retry_after, permanent = _classify_exception(
            exc, uploading=uploading, used_proxy=used_proxy
        )
        emit(
            {
                "type": "tweet_failed",
                "batch_id": batch_id,
                "task_id": task_id,
                "tweet_id": tweet_id,
                "username": username,
                "tweet_url": tweet_url,
                "error_type": err_type.value,
                "error_message": redact_text(err_msg),
                "retry_after_sec": retry_after,
                "permanent": permanent,
            }
        )
        return False
    finally:
        _cleanup_stage(downloader, stage_dir)


def _execute_task(
    task: dict[str, Any],
    *,
    batch_id: str,
    cfg: AppConfig,
    proxy_router: ProxyRouter,
    cookies_file: Path | None,
    downloader: Any,
    uploader: Any,
    probe_fn: Any,
    emit: Callable[[dict[str, Any]], None],
) -> bool:
    task_type = str(task.get("task_type") or task.get("task_kind") or "tweet").strip().lower()
    task_id = task.get("task_id", task.get("id"))
    username = str(task.get("username", "")).strip().lstrip("@")
    media_type = str(task.get("media_type") or cfg.default_media_type or "all")
    max_duration = int(task.get("max_duration") if task.get("max_duration") is not None else cfg.default_max_duration)

    try:
        use_proxy = task.get("use_proxy")
        force_proxy = bool(use_proxy) if use_proxy is not None else None
        proxy_url = proxy_router.resolve_proxy(username, force_proxy=force_proxy, node=cfg.node_role)
    except Exception as exc:
        err_type, err_msg, retry_after, permanent = _classify_exception(
            exc, uploading=False, used_proxy=False
        )
        if task_type in {"account_backfill", "backfill"}:
            emit(
                {
                    "type": "backfill_failed",
                    "batch_id": batch_id,
                    "task_id": task_id,
                    "username": username,
                    "error_type": err_type.value,
                    "error_message": redact_text(err_msg),
                    "retry_after_sec": retry_after,
                    "permanent": permanent,
                }
            )
        else:
            emit(
                {
                    "type": "tweet_failed",
                    "batch_id": batch_id,
                    "task_id": task_id,
                    "tweet_id": str(task.get("tweet_id", "")),
                    "username": username,
                    "error_type": err_type.value,
                    "error_message": redact_text(err_msg),
                    "retry_after_sec": retry_after,
                    "permanent": permanent,
                }
            )
        return False

    if task_type in {"account_backfill", "backfill"}:
        completed_ids = {str(t) for t in (task.get("completed_tweet_ids") or []) if str(t).strip()}
        limit = int(task.get("limit", 0) or 0)
        try:
            probed = probe_fn(
                username,
                cfg,
                completed_tweet_ids=completed_ids,
                proxy_url=proxy_url,
                cookies_file=cookies_file,
                limit=limit,
            )
        except Exception as exc:
            err_type, err_msg, retry_after, permanent = _classify_exception(
                exc, uploading=False, used_proxy=(proxy_url is not None)
            )
            emit(
                {
                    "type": "backfill_failed",
                    "batch_id": batch_id,
                    "task_id": task_id,
                    "username": username,
                    "error_type": err_type.value,
                    "error_message": redact_text(err_msg),
                    "retry_after_sec": retry_after,
                    "permanent": permanent,
                }
            )
            return False

        succeeded = 0
        failed = 0
        last_tweet_id: str | None = None
        for pt in probed:
            pt_id = str(getattr(pt, "tweet_id", "")).strip()
            pt_user = str(getattr(pt, "username", username) or username).strip().lstrip("@")
            pt_url = str(getattr(pt, "tweet_url", "") or f"https://x.com/{pt_user}/status/{pt_id}")
            pt_date = str(getattr(pt, "tweet_date", "") or "")
            if pt_id and (last_tweet_id is None or pt_id > last_tweet_id):
                last_tweet_id = pt_id
            ok = _process_single_tweet(
                batch_id=batch_id,
                task_id=task_id,
                username=pt_user,
                tweet_id=pt_id,
                tweet_url=pt_url,
                tweet_date=pt_date,
                proxy_url=proxy_url,
                cookies_file=cookies_file,
                media_type=media_type,
                max_duration=max_duration,
                downloader=downloader,
                uploader=uploader,
                emit=emit,
                cfg=cfg,
            )
            if ok:
                succeeded += 1
            else:
                failed += 1

        emit(
            {
                "type": "backfill_completed",
                "batch_id": batch_id,
                "task_id": task_id,
                "username": username,
                "last_tweet_id": last_tweet_id,
                "succeeded": succeeded,
                "failed": failed,
                "mark_completed": True,
            }
        )
        return failed == 0

    tweet_id = str(task.get("tweet_id", "")).strip()
    tweet_url = str(task.get("tweet_url") or f"https://x.com/{username}/status/{tweet_id}")
    tweet_date = str(task.get("tweet_created_at") or task.get("tweet_date") or "")
    return _process_single_tweet(
        batch_id=batch_id,
        task_id=task_id,
        username=username,
        tweet_id=tweet_id,
        tweet_url=tweet_url,
        tweet_date=tweet_date,
        proxy_url=proxy_url,
        cookies_file=cookies_file,
        media_type=media_type,
        max_duration=max_duration,
        downloader=downloader,
        uploader=uploader,
        emit=emit,
        cfg=cfg,
    )


def run_manifest(
    manifest: dict[str, Any],
    cfg: AppConfig,
    *,
    emit_fn: Callable[[dict[str, Any]], None] | None = None,
    downloader: Any = None,
    uploader: Any = None,
    probe_fn: Any = None,
    proxy_router: ProxyRouter | None = None,
) -> int:
    """Execute one batch manifest and return 0 if all tasks succeed, 2 on partial/full failure."""
    batch_id = str(manifest.get("batch_id") or "batch_unknown")
    tasks = list(manifest.get("tasks") or [])

    if downloader is None:
        from xdl.downloader import TweetDownloader

        downloader = TweetDownloader(cfg)
    if uploader is None:
        from xdl.drive_uploader import DriveUploader

        uploader = DriveUploader(cfg)
    if probe_fn is None:
        from xdl.probe import probe_account_incremental

        probe_fn = probe_account_incremental
    if proxy_router is None:
        proxy_router = ProxyRouter(cfg)

    cookies_file = materialize_cookies_file(cfg)
    emit_lock = threading.Lock()

    def _safe_emit(event: dict[str, Any]) -> None:
        if emit_fn is not None:
            with emit_lock:
                emit_fn(event)
            return
        line = json.dumps(event, ensure_ascii=False)
        with emit_lock:
            sys.stdout.write(line + "\n")
            sys.stdout.flush()

    if not tasks:
        return 0

    def _emit_heartbeat() -> None:
        _safe_emit(
            {
                "type": "heartbeat",
                "batch_id": batch_id,
                "node": cfg.node_role,
                "ts": time.time(),
            }
        )

    raw_hb_interval = manifest.get("heartbeat_interval_sec")
    try:
        if raw_hb_interval is not None:
            hb_interval = float(raw_hb_interval)
        elif (cfg.node_role or "").strip().lower() == "altare":
            hb_interval = 30.0
        else:
            hb_interval = 0.0
    except (TypeError, ValueError):
        hb_interval = 0.0

    manifest_conc = int(manifest.get("concurrency") or 0)
    if manifest_conc > 0:
        configured_conc = manifest_conc
    elif (cfg.node_role or "").strip().lower() == "altare":
        configured_conc = int(cfg.altare_concurrency)
    else:
        configured_conc = int(cfg.box_worker_concurrency)
    max_workers = max(1, min(configured_conc, len(tasks)))

    _emit_heartbeat()
    stop_hb = threading.Event()
    hb_thread: threading.Thread | None = None
    if hb_interval > 0:
        def _heartbeat_loop() -> None:
            while not stop_hb.wait(hb_interval):
                _emit_heartbeat()

        hb_thread = threading.Thread(target=_heartbeat_loop, name=f"xdl-hb-{batch_id}", daemon=True)
        hb_thread.start()

    all_ok = True
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = [
                pool.submit(
                    _execute_task,
                    task,
                    batch_id=batch_id,
                    cfg=cfg,
                    proxy_router=proxy_router,
                    cookies_file=cookies_file,
                    downloader=downloader,
                    uploader=uploader,
                    probe_fn=probe_fn,
                    emit=_safe_emit,
                )
                for task in tasks
            ]
            for fut in as_completed(futures):
                try:
                    if not fut.result():
                        all_ok = False
                except Exception as exc:
                    all_ok = False
                    logger.error("Unhandled worker future exception: %s", redact_text(str(exc)))
    finally:
        stop_hb.set()
        if hb_thread is not None:
            hb_thread.join(timeout=2.0)

    return 0 if all_ok else 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m xdl.worker", description="One-shot Box batch worker")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--batch-stdin", action="store_true", help="Read JSON manifest from stdin")
    src.add_argument("--batch-file", type=str, help="Path to JSON manifest file")
    parser.add_argument("--env", type=str, default=None, help="Optional .env path")
    args = parser.parse_args(argv)

    cfg = load_config(env_path=args.env)
    setup_logging(cfg, component=f"{cfg.node_role or 'box'}-worker")

    try:
        if args.batch_stdin:
            raw = sys.stdin.read()
        else:
            raw = Path(args.batch_file).read_text(encoding="utf-8")
        manifest = json.loads(raw)
        if not isinstance(manifest, dict):
            raise ValueError("Manifest JSON must be an object")
    except Exception as exc:
        err_event = {
            "type": "batch_error",
            "error_type": ErrorType.BOX_LIFECYCLE_ERROR.value,
            "error_message": redact_text(f"Invalid manifest: {exc}"),
        }
        sys.stdout.write(json.dumps(err_event, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 1

    return run_manifest(manifest, cfg)


if __name__ == "__main__":
    raise SystemExit(main())
