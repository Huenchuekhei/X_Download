"""Isolated single-tweet downloader with disk headroom checks and safe temp cleanup."""

from __future__ import annotations

import inspect
import json
import logging
import os
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from xdl.config import AppConfig, materialize_cookies_file
from xdl.errors import DownloadError, ErrorType, classify_download_error
from xdl.redact import register_secrets

logger = logging.getLogger("xdl.downloader")

_IGNORED_TEMP_SUFFIXES = frozenset({".part", ".tmp", ".crdownload"})


def check_disk_headroom(path: Path, min_free_mb: int) -> tuple[bool, int]:
    """Return (ok, free_mb) for the filesystem backing `path`."""
    probe_path = Path(path).expanduser()
    while not probe_path.exists():
        parent = probe_path.parent
        if parent == probe_path:
            break
        probe_path = parent

    if not probe_path.exists():
        probe_path = Path.cwd()

    usage = shutil.disk_usage(probe_path)
    free_mb = int(usage.free // (1024 * 1024))
    required = max(0, int(min_free_mb or 0))
    return (free_mb >= required), free_mb


def sweep_orphan_temp_dirs(temp_dir: Path, active_prefixes: set[str] | None = None) -> int:
    """Remove orphaned stage directories and stale temp configs from `temp_dir`."""
    base = Path(temp_dir)
    if not base.is_dir():
        return 0

    prefixes = {p for p in (active_prefixes or set()) if p}
    removed = 0
    for entry in base.iterdir():
        name = entry.name
        if any(name.startswith(prefix) for prefix in prefixes):
            continue
        if entry.is_dir() and name.startswith("task_"):
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
        elif entry.is_file() and name.startswith(".gdl_") and name.endswith(".json"):
            try:
                entry.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
    return removed


def _normalize_media_type(media_type: str) -> str:
    norm = str(media_type or "all").strip().lower()
    if norm in {"video", "videos"}:
        return "videos"
    if norm in {"image", "images", "photo", "photos"}:
        return "images"
    return "all"


def _build_file_filter(media_type: str = "all", max_duration: int = 0) -> str | None:
    kind = _normalize_media_type(media_type)
    max_dur = max(0, int(max_duration or 0))

    if kind == "images":
        return "(locals().get('type') == 'photo' or extension in exts_image)"
    if kind == "videos":
        if max_dur > 0:
            return (
                "((locals().get('type') in ('video', 'animated_gif') "
                "or extension in exts_video) "
                f"and (locals().get('duration') or 0) <= {max_dur})"
            )
        return "(locals().get('type') in ('video', 'animated_gif') or extension in exts_video)"
    if max_dur > 0:
        return (
            "((locals().get('type') != 'video' and extension not in exts_video) "
            f"or (locals().get('duration') or 0) <= {max_dur})"
        )
    return None


def _register_proxy_secret(proxy_url: str | None) -> None:
    if not proxy_url:
        return
    try:
        parsed = urlsplit(proxy_url)
        if parsed.password:
            register_secrets(parsed.password)
    except ValueError:
        pass


def _write_secure_json(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(payload, indent=2, ensure_ascii=False)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
    finally:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return path


def _invoke_runner(
    runner: Callable[..., Any] | None,
    cmd: list[str],
    env: dict[str, str],
    timeout_sec: int = 300,
) -> tuple[int, str, str]:
    if runner is None:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout_sec,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    sig = inspect.signature(runner)
    params = sig.parameters
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: dict[str, Any] = {}
    candidate_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "timeout": timeout_sec,
    }
    for key, val in candidate_kwargs.items():
        if accepts_kwargs or key in params:
            kwargs[key] = val

    result = runner(cmd, **kwargs)
    if isinstance(result, str):
        return 0, result, ""
    rc = int(getattr(result, "returncode", 0))
    stdout = str(getattr(result, "stdout", "") or "")
    stderr = str(getattr(result, "stderr", "") or "")
    return rc, stdout, stderr


def _collect_stage_files(stage_dir: Path) -> list[Path]:
    if not stage_dir.is_dir():
        return []
    collected: list[Path] = []
    for item in stage_dir.rglob("*"):
        if not item.is_file():
            continue
        name = item.name
        if name.startswith("."):
            continue
        if item.suffix.lower() in _IGNORED_TEMP_SUFFIXES or name.endswith(".part"):
            continue
        try:
            if item.stat().st_size > 0:
                collected.append(item)
        except OSError:
            continue
    collected.sort(key=lambda p: str(p))
    return collected


class TweetDownloader:
    """Downloads a single tweet's media into an isolated staging directory without pre-marking archive."""

    def __init__(self, cfg: AppConfig, *, runner: Callable[..., Any] | None = None) -> None:
        self.cfg = cfg
        self._runner = runner

    @staticmethod
    def cleanup_stage_dir(stage_dir: Path) -> None:
        """Safely remove a tweet staging directory and all files inside it."""
        target = Path(stage_dir)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)

    def download_tweet(
        self,
        *,
        username: str,
        tweet_id: str,
        tweet_url: str,
        task_id: int,
        proxy_url: str | None = None,
        cookies_file: Path | str | None = None,
        media_type: str = "all",
        max_duration: int = 0,
    ) -> tuple[list[Path], Path]:
        """Download tweet media into `temp_dir/task_<task_id>_<tweet_id>` and return (files, stage_dir)."""
        temp_dir = Path(self.cfg.temp_dir) if self.cfg.temp_dir else (Path(self.cfg.xdl_home) / "tmp")
        temp_dir.mkdir(parents=True, exist_ok=True)

        ok_disk, free_mb = check_disk_headroom(temp_dir, self.cfg.disk_min_free_mb)
        if not ok_disk:
            raise DownloadError(
                ErrorType.DISK_LOW,
                f"Insufficient disk headroom in {temp_dir}: {free_mb} MiB free < {self.cfg.disk_min_free_mb} MiB",
            )

        clean_user = str(username or "").strip().lstrip("@")
        clean_tid = str(tweet_id or "").strip()
        target_url = str(tweet_url or "").strip() or f"https://x.com/{clean_user}/status/{clean_tid}"
        _register_proxy_secret(proxy_url)

        resolved_cookies: Path | None = None
        if cookies_file:
            candidate = Path(cookies_file).expanduser()
            resolved_cookies = candidate if candidate.is_file() else Path(str(cookies_file))
        else:
            resolved_cookies = materialize_cookies_file(self.cfg)

        twitter_opts: dict[str, Any] = {
            "filename": f"{clean_user}_{{date}}_{{tweet_id}}_{{num:>03}}.{{extension}}",
            "directory": [],
            "retries": 3,
            "videos": True,
            "cards": False,
            "quoted": False,
            "conversations": False,
            "pinned": True,
            "replies": True,
            "retweets": False,
        }
        file_filter = _build_file_filter(media_type, max_duration)
        if file_filter:
            twitter_opts["file-filter"] = file_filter
        if resolved_cookies is not None:
            twitter_opts["cookies"] = str(resolved_cookies)

        # Intentionally omit "archive" so gallery-dl never marks tweets done before Drive verification.
        gdl_config: dict[str, Any] = {
            "extractor": {
                "twitter": twitter_opts,
            },
            "downloader": {
                "rate": "4M",
                "retries": 3,
                "part": True,
            },
            "output": {
                "mode": "terminal",
                "shorten": True,
            },
        }
        if proxy_url:
            gdl_config["extractor"]["proxy"] = proxy_url
            gdl_config["downloader"]["proxy"] = proxy_url

        stage_dir = temp_dir / f"task_{int(task_id)}_{clean_tid}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = temp_dir / f".gdl_dl_{int(task_id)}_{clean_tid}_{uuid.uuid4().hex[:8]}.json"

        try:
            _write_secure_json(cfg_path, gdl_config)
            # Never pass --proxy on CLI args so credentials cannot leak in process listings.
            cmd = [
                sys.executable,
                "-m",
                "gallery_dl",
                "--config",
                str(cfg_path),
                "-d",
                str(stage_dir),
                target_url,
            ]
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"

            try:
                returncode, stdout, stderr = _invoke_runner(self._runner, cmd, env)
            except subprocess.TimeoutExpired as exc:
                self.cleanup_stage_dir(stage_dir)
                err_type, summary, retry_after = classify_download_error(
                    f"gallery-dl timed out: {exc}",
                    used_proxy=bool(proxy_url),
                )
                raise DownloadError(err_type, summary, retry_after_sec=retry_after) from exc
            except OSError as exc:
                self.cleanup_stage_dir(stage_dir)
                err_type, summary, retry_after = classify_download_error(
                    str(exc),
                    used_proxy=bool(proxy_url),
                )
                raise DownloadError(err_type, summary, retry_after_sec=retry_after) from exc
        finally:
            try:
                cfg_path.unlink(missing_ok=True)
            except OSError:
                pass

        files = _collect_stage_files(stage_dir)
        if returncode != 0 or not files:
            err_text = (stderr or stdout or f"gallery-dl exited with code {returncode}; no media files produced").strip()
            self.cleanup_stage_dir(stage_dir)
            err_type, summary, retry_after = classify_download_error(
                err_text,
                used_proxy=bool(proxy_url),
            )
            raise DownloadError(err_type, summary, retry_after_sec=retry_after)

        return files, stage_dir


__all__ = [
    "TweetDownloader",
    "check_disk_headroom",
    "sweep_orphan_temp_dirs",
]
