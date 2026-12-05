"""Incremental tweet media probing, 4K detection, and byte-size estimation."""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from xdl.config import AppConfig, materialize_cookies_file
from xdl.errors import DownloadError, ErrorType, classify_download_error
from xdl.redact import redact_text, register_secrets

logger = logging.getLogger("xdl.probe")

_TWITTER_SNOWFLAKE_EPOCH_MS = 1288834974657
_URL_RES_RE = re.compile(r"/(\d{3,5})x(\d{3,5})(?=/|$|\?)")
_VIDEO_EXTS = frozenset({"mp4", "mov", "webm", "m4v", "ts"})
_IMAGE_EXTS = frozenset({"jpg", "jpeg", "png", "gif", "webp", "avif"})


@dataclass
class ProbedMedia:
    """Single media item discovered on a tweet."""

    tweet_id: str
    username: str
    media_index: int
    media_type: str
    tweet_date: str
    width: int
    height: int
    duration_sec: float
    bitrate: int
    estimated_bytes: int
    is_4k: bool
    url: str


@dataclass
class ProbedTweet:
    """Aggregated probed metadata for a single tweet and its media items."""

    tweet_id: str
    username: str
    tweet_url: str
    tweet_date: str
    media: list[ProbedMedia]
    estimated_bytes: int
    is_4k: bool
    max_width: int = 0
    max_height: int = 0


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None or value == "":
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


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


def _decode_snowflake_date(tweet_id: str) -> str:
    raw = str(tweet_id or "").strip()
    if raw.isascii() and raw.isdigit() and len(raw) >= 15:
        val = int(raw)
        if val > 4194304:
            ts_sec = ((val >> 22) + _TWITTER_SNOWFLAKE_EPOCH_MS) / 1000.0
            try:
                return datetime.fromtimestamp(ts_sec, tz=timezone.utc).strftime("%Y-%m-%d")
            except (OverflowError, OSError, ValueError):
                return ""
    return ""


def detect_is_4k(
    width: int,
    height: int,
    url: str = "",
    *,
    min_width: int = 3840,
    min_height: int = 2160,
) -> bool:
    """Return True if dimensions or URL resolution segment meet 4K thresholds."""
    w = _safe_int(width, 0)
    h = _safe_int(height, 0)
    if w > 0 and h > 0:
        if max(w, h) >= min_width or min(w, h) >= min_height:
            return True
    elif w >= min_width or h >= min_height:
        return True

    if url:
        for match in _URL_RES_RE.finditer(str(url)):
            uw = _safe_int(match.group(1), 0)
            uh = _safe_int(match.group(2), 0)
            if max(uw, uh) >= min_width or min(uw, uh) >= min_height:
                return True
    return False


def _is_video_candidate(meta: dict[str, Any], url: str) -> bool:
    media_type = str(meta.get("type") or meta.get("media_type") or "").strip().lower()
    if media_type in {"video", "animated_gif"}:
        return True
    ext = str(meta.get("extension") or "").strip().lower().lstrip(".")
    if ext in _VIDEO_EXTS:
        return True
    target = str(url or meta.get("url") or "").lower()
    if any(f".{vext}" in target for vext in _VIDEO_EXTS):
        return True
    if "video.twimg.com" in target or "/vid/" in target:
        return True
    return False


def estimate_media_bytes(
    meta: dict[str, Any],
    url: str = "",
    *,
    head_fn: Callable[[str], int] | None = None,
) -> int:
    """Estimate media size in bytes from bitrate*duration/8, filesize, or HEAD fallback for videos."""
    if not isinstance(meta, dict):
        meta = {}

    bitrate = _safe_int(meta.get("bitrate"), 0)
    duration = _safe_float(meta.get("duration"), 0.0)
    if duration <= 0.0:
        duration = _safe_float(meta.get("duration_sec"), 0.0)
    if duration <= 0.0:
        duration_ms = _safe_float(meta.get("duration_ms") or meta.get("durationMillis"), 0.0)
        if duration_ms > 0.0:
            duration = duration_ms / 1000.0

    if bitrate > 0 and duration > 0.0:
        return max(1, int(bitrate * duration / 8.0))

    for key in ("filesize", "file_size", "size", "content_length"):
        val = _safe_int(meta.get(key), 0)
        if val > 0:
            return val

    target_url = str(url or meta.get("url") or "").strip()
    if head_fn is not None and target_url and _is_video_candidate(meta, target_url):
        try:
            head_size = _safe_int(head_fn(target_url), 0)
            if head_size > 0:
                return head_size
        except Exception:
            pass

    return 0


def _invoke_runner(
    runner: Callable[..., Any] | None,
    cmd: list[str],
    env: dict[str, str],
    timeout_sec: int = 180,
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
    if isinstance(result, (list, tuple)) and not hasattr(result, "returncode"):
        return 0, json.dumps(result), ""
    rc = _safe_int(getattr(result, "returncode", 0), 0)
    stdout = str(getattr(result, "stdout", "") or "")
    stderr = str(getattr(result, "stderr", "") or "")
    return rc, stdout, stderr


def _parse_dump_json_items(stdout: str) -> list[tuple[str, dict[str, Any]]]:
    text = (stdout or "").strip()
    if not text:
        return []

    raw_entries: list[Any] = []
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            # Could be a list of gallery-dl entries OR a single [tag, url, meta] tuple
            if (
                len(parsed) >= 2
                and isinstance(parsed[0], int)
                and not isinstance(parsed[0], bool)
            ):
                raw_entries = [parsed]
            else:
                raw_entries = parsed
        elif isinstance(parsed, dict):
            raw_entries = [parsed]
    except json.JSONDecodeError:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw_entries.append(json.loads(stripped))
            except json.JSONDecodeError:
                continue

    media_items: list[tuple[str, dict[str, Any]]] = []
    for entry in raw_entries:
        if isinstance(entry, dict):
            url = str(entry.get("url") or entry.get("media_url") or "")
            media_items.append((url, entry))
        elif isinstance(entry, (list, tuple)):
            if len(entry) >= 3 and isinstance(entry[1], str) and isinstance(entry[2], dict):
                media_items.append((entry[1], entry[2]))
            elif len(entry) == 2 and isinstance(entry[1], dict) and entry[1].get("url"):
                media_items.append((str(entry[1]["url"]), entry[1]))
    return media_items


def _extract_username(meta: dict[str, Any], fallback: str) -> str:
    for container_key in ("author", "user"):
        container = meta.get(container_key)
        if isinstance(container, dict):
            for name_key in ("name", "nick", "screen_name", "username"):
                val = str(container.get(name_key) or "").strip().lstrip("@")
                if val:
                    return val
    for direct_key in ("username", "screen_name", "author_name"):
        val = str(meta.get(direct_key) or "").strip().lstrip("@")
        if val:
            return val
    return fallback


def _extract_media_type(meta: dict[str, Any], url: str) -> str:
    raw = str(meta.get("type") or meta.get("media_type") or "").strip().lower()
    if raw:
        return raw
    ext = str(meta.get("extension") or "").strip().lower().lstrip(".")
    if ext in _VIDEO_EXTS or _is_video_candidate(meta, url):
        return "video"
    if ext in _IMAGE_EXTS:
        return "photo"
    return "photo"


def probe_account_incremental(
    username: str,
    cfg: AppConfig,
    *,
    completed_tweet_ids: set[str],
    proxy_url: str | None = None,
    cookies_file: Path | str | None = None,
    limit: int = 0,
    runner: Callable[..., Any] | None = None,
) -> list[ProbedTweet]:
    """Run gallery-dl --dump-json for an account, stopping after consecutive completed tweets."""
    clean_user = str(username or "").strip().lstrip("@")
    if not clean_user:
        raise ValueError("username must not be empty")

    _register_proxy_secret(proxy_url)
    completed_set = {str(tid).strip() for tid in (completed_tweet_ids or set()) if str(tid).strip()}

    resolved_cookies: Path | None = None
    if cookies_file:
        candidate = Path(cookies_file).expanduser()
        if candidate.is_file():
            resolved_cookies = candidate
        else:
            resolved_cookies = Path(str(cookies_file))
    else:
        resolved_cookies = materialize_cookies_file(cfg)

    twitter_opts: dict[str, Any] = {
        "videos": True,
        "cards": False,
        "quoted": False,
        "conversations": False,
        "pinned": True,
        "replies": True,
        "retweets": False,
        "retries": 3,
    }
    if resolved_cookies is not None:
        twitter_opts["cookies"] = str(resolved_cookies)

    gdl_config: dict[str, Any] = {
        "extractor": {
            "twitter": twitter_opts,
        },
        "downloader": {
            "retries": 3,
        },
        "output": {
            "mode": "terminal",
        },
    }
    if proxy_url:
        gdl_config["extractor"]["proxy"] = proxy_url
        gdl_config["downloader"]["proxy"] = proxy_url

    base_tmp = Path(cfg.temp_dir) if cfg.temp_dir else Path(tempfile.gettempdir())
    cfg_path = base_tmp / f".gdl_probe_{clean_user}_{uuid.uuid4().hex[:10]}.json"

    try:
        _write_secure_json(cfg_path, gdl_config)
        cmd = [
            sys.executable,
            "-m",
            "gallery_dl",
            "--config",
            str(cfg_path),
            "--dump-json",
        ]
        if limit and int(limit) > 0:
            cmd.extend(["--range", f"1-{int(limit)}"])
        cmd.append(f"https://x.com/{clean_user}")

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"

        try:
            returncode, stdout, stderr = _invoke_runner(runner, cmd, env)
        except subprocess.TimeoutExpired as exc:
            err_type, summary, retry_after = classify_download_error(
                f"gallery-dl probe timed out: {exc}",
                used_proxy=bool(proxy_url),
            )
            raise DownloadError(err_type, summary, retry_after_sec=retry_after) from exc
        except OSError as exc:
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

    if returncode != 0:
        err_text = (stderr or stdout or f"gallery-dl exited with code {returncode}").strip()
        err_type, summary, retry_after = classify_download_error(
            err_text,
            used_proxy=bool(proxy_url),
        )
        raise DownloadError(err_type, summary, retry_after_sec=retry_after)

    raw_items = _parse_dump_json_items(stdout)
    if not raw_items:
        return []

    # Group media items by tweet_id preserving encounter order.
    tweet_order: list[str] = []
    grouped_media: dict[str, list[ProbedMedia]] = {}
    tweet_urls: dict[str, str] = {}
    tweet_dates: dict[str, str] = {}
    tweet_users: dict[str, str] = {}

    for url, meta in raw_items:
        tid = str(meta.get("tweet_id") or meta.get("id") or "").strip()
        if not tid:
            continue
        t_user = _extract_username(meta, clean_user)
        t_date = str(
            meta.get("date") or meta.get("tweet_date") or meta.get("created_at") or ""
        ).strip()
        if not t_date:
            t_date = _decode_snowflake_date(tid)

        if tid not in grouped_media:
            tweet_order.append(tid)
            grouped_media[tid] = []
            tweet_users[tid] = t_user
            tweet_dates[tid] = t_date
            tweet_urls[tid] = (
                str(meta.get("tweet_url") or "").strip()
                or f"https://x.com/{t_user}/status/{tid}"
            )
        elif not tweet_dates[tid] and t_date:
            tweet_dates[tid] = t_date

        media_list = grouped_media[tid]
        media_index = _safe_int(meta.get("num") or meta.get("media_index"), len(media_list) + 1)
        media_type = _extract_media_type(meta, url)
        width = _safe_int(meta.get("width"), 0)
        height = _safe_int(meta.get("height"), 0)
        duration_sec = _safe_float(meta.get("duration") or meta.get("duration_sec"), 0.0)
        if duration_sec <= 0.0:
            dur_ms = _safe_float(meta.get("duration_ms") or meta.get("durationMillis"), 0.0)
            if dur_ms > 0.0:
                duration_sec = dur_ms / 1000.0
        bitrate = _safe_int(meta.get("bitrate"), 0)
        est_bytes = estimate_media_bytes(meta, url)
        is_4k = detect_is_4k(
            width,
            height,
            url,
            min_width=cfg.heavy_4k_min_width,
            min_height=cfg.heavy_4k_min_height,
        )

        media_list.append(
            ProbedMedia(
                tweet_id=tid,
                username=t_user,
                media_index=media_index,
                media_type=media_type,
                tweet_date=t_date or tweet_dates[tid],
                width=width,
                height=height,
                duration_sec=duration_sec,
                bitrate=bitrate,
                estimated_bytes=est_bytes,
                is_4k=is_4k,
                url=url,
            )
        )

    probed_tweets: list[ProbedTweet] = []
    consecutive_skips = 0
    stop_after = max(0, int(cfg.stop_after_skips or 0))

    for tid in tweet_order:
        if tid in completed_set:
            consecutive_skips += 1
            if stop_after > 0 and consecutive_skips >= stop_after:
                logger.info(
                    "Stopping probe for @%s after %d consecutive completed tweets",
                    clean_user,
                    consecutive_skips,
                )
                break
            continue

        consecutive_skips = 0
        media_list = grouped_media[tid]
        probed_tweets.append(
            ProbedTweet(
                tweet_id=tid,
                username=tweet_users[tid],
                tweet_url=tweet_urls[tid],
                tweet_date=tweet_dates[tid],
                media=media_list,
                estimated_bytes=sum(m.estimated_bytes for m in media_list),
                is_4k=any(m.is_4k for m in media_list),
                max_width=max((m.width for m in media_list), default=0),
                max_height=max((m.height for m in media_list), default=0),
            )
        )

    logger.debug(
        "Probed @%s: %d new tweets (skipped %d total completed)",
        redact_text(clean_user),
        len(probed_tweets),
        len(tweet_order) - len(probed_tweets),
    )
    return probed_tweets


__all__ = [
    "ProbedMedia",
    "ProbedTweet",
    "detect_is_4k",
    "estimate_media_bytes",
    "probe_account_incremental",
]
