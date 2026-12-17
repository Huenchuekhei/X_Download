#!/usr/bin/env python3
"""XDL Web & Desktop Server: responsive web workspace plus a real gallery-dl backend."""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import configparser
import copy
import ctypes
import errno
import getpass
import inspect
import json
import mimetypes
import os
import re
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import webbrowser
import zipfile
from datetime import date, datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse


BASE_DIR = Path(__file__).resolve().parent
APP_DIR = BASE_DIR / "xdl-gui"
DEFAULT_PORT = 8765
CLOUD_MODE_ENV = os.environ.get("XDL_CLOUD_MODE", "").strip().lower() in {"1", "true", "yes"}

sys.path.insert(0, str(BASE_DIR))
import x_downloader as xdl  # noqa: E402
import xdl_auth  # noqa: E402

STATE_FILE = xdl.XDL_HOME / "gui_state.json"
AUTH_FILE = xdl.XDL_HOME / "auth.json"
AUTH_DB_FILE = xdl.XDL_HOME / "auth.sqlite3"
RCLONE_CONFIG_FILE = xdl.XDL_HOME / "rclone.conf"
CLOUD_TARGET_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,31}:(?!.*\.\.)[\w./@-]{0,128}$")
CLOUD_SYNC_PROFILES = {
    "conservative": {
        "label": "省内存",
        "transfers": 2,
        "checkers": 4,
        "buffer_size": "4M",
        "drive_chunk_size": "16M",
        "pacer_min_sleep": "50ms",
        "pacer_burst": 100,
    },
    "balanced": {
        "label": "均衡",
        "transfers": 3,
        "checkers": 6,
        "buffer_size": "8M",
        "drive_chunk_size": "32M",
        "pacer_min_sleep": "10ms",
        "pacer_burst": 200,
    },
    "fast": {
        "label": "高速",
        "transfers": 6,
        "checkers": 12,
        "buffer_size": "16M",
        "drive_chunk_size": "128M",
        "pacer_min_sleep": "10ms",
        "pacer_burst": 200,
    },
}
RCLONE_TRANSFERS = CLOUD_SYNC_PROFILES["balanced"]["transfers"]
RCLONE_CHECKERS = CLOUD_SYNC_PROFILES["balanced"]["checkers"]
RCLONE_BUFFER_SIZE = CLOUD_SYNC_PROFILES["balanced"]["buffer_size"]
RCLONE_DRIVE_CHUNK_SIZE = CLOUD_SYNC_PROFILES["balanced"]["drive_chunk_size"]
CLOUD_BATCH_BYTES_THRESHOLD = 128 * 1024 * 1024
CLOUD_BATCH_FILES_THRESHOLD = 30
CLOUD_FREE_SPACE_FLOOR_BYTES = 2 * 1024 * 1024 * 1024
DISK_RESERVE_MIN_GB = 3.0
DISK_RESERVE_MIN_PERCENT = 10
DISK_RESUME_HYSTERESIS_BYTES = 256 * 1024 * 1024
DISK_MONITOR_INTERVAL_SEC = 2.0
STAGE_FILE_MIN_AGE_SEC = 5.0
STAGE_SYNC_BYTES_THRESHOLD = 512 * 1024 * 1024
STAGE_SYNC_FILES_THRESHOLD = 40
STAGE_SYNC_WARNING_HEADROOM_BYTES = 2 * 1024 * 1024 * 1024
CLOUD_SYNC_FAILURES_MAX = 500
DRIVE_NAME_QUERY_BATCH = 20
_CACHED_SYSTEM_RAM_MB: int | None = None
_CACHED_CGROUP_RAM_MB: int | None = None


def _read_cgroup_limit_bytes(path: Path) -> int | None:
    """Read a positive numeric cgroup byte limit, ignoring 'max' or unlimited sentinels."""
    try:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    if not text.isdigit():
        return None
    val = int(text)
    if val <= 0 or val >= (1 << 60):
        return None
    return val


def _detect_cgroup_ram_limit_mb(
    proc_cgroup: Path = Path("/proc/self/cgroup"),
    cgroup_root: Path = Path("/sys/fs/cgroup"),
) -> int:
    """Return effective Linux cgroup / systemd MemoryMax/MemoryHigh limit in MiB, or 0."""
    limits_bytes: list[int] = []

    def _scan_ancestors(leaf: Path, boundary: Path, filenames: tuple[str, ...]) -> None:
        cur = leaf
        while True:
            for fname in filenames:
                val = _read_cgroup_limit_bytes(cur / fname)
                if val is not None:
                    limits_bytes.append(val)
            if cur == boundary or cur.parent == cur:
                break
            cur = cur.parent
            try:
                if not cur.is_relative_to(boundary):
                    break
            except ValueError:
                break

    saw_v2 = False
    try:
        if proc_cgroup.is_file():
            for raw_line in proc_cgroup.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = raw_line.strip().split(":", 2)
                if len(parts) != 3:
                    continue
                _, controllers, rel_raw = parts
                rel = rel_raw.strip().lstrip("/")
                if controllers == "":
                    saw_v2 = True
                    leaf = cgroup_root / rel if rel else cgroup_root
                    _scan_ancestors(leaf, cgroup_root, ("memory.max", "memory.high"))
                elif "memory" in controllers.split(","):
                    mem_root = cgroup_root / "memory"
                    leaf = mem_root / rel if rel else mem_root
                    _scan_ancestors(leaf, mem_root, ("memory.limit_in_bytes",))
    except OSError:
        pass

    if not saw_v2 and cgroup_root.is_dir():
        _scan_ancestors(cgroup_root, cgroup_root, ("memory.max", "memory.high"))

    if not limits_bytes:
        return 0
    return min(limits_bytes) // (1024 * 1024)


def _detect_host_ram_mb() -> int:
    """Return physical host RAM in MiB, or 0 if unavailable."""
    ram_mb = 0
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemTotal:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        ram_mb = int(parts[1]) // 1024
                    break
    except OSError:
        ram_mb = 0
    if ram_mb <= 0 and sys.platform == "win32":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]
            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                ram_mb = int(stat.ullTotalPhys // (1024 * 1024))
        except Exception:
            ram_mb = 0
    return ram_mb


def _detect_system_ram_mb() -> int:
    """Return effective RAM budget in MiB (min of host RAM and systemd/cgroup limit)."""
    global _CACHED_SYSTEM_RAM_MB, _CACHED_CGROUP_RAM_MB
    if _CACHED_SYSTEM_RAM_MB is not None:
        return _CACHED_SYSTEM_RAM_MB
    host_mb = _detect_host_ram_mb()
    cgroup_mb = _detect_cgroup_ram_limit_mb()
    _CACHED_CGROUP_RAM_MB = cgroup_mb
    candidates = [v for v in (host_mb, cgroup_mb) if v > 0]
    effective = min(candidates) if candidates else 0
    _CACHED_SYSTEM_RAM_MB = effective
    return effective


def _resolve_cloud_sync_tuning(
    profile: str | None,
    ram_mb: int | None = None,
    cgroup_mb: int | None = None,
) -> dict:
    """Resolve effective rclone tuning flags with OOM guardrails for host and systemd cgroup limits."""
    key = str(profile or "balanced").strip().lower()
    if key not in CLOUD_SYNC_PROFILES:
        key = "balanced"
    base_cfg = CLOUD_SYNC_PROFILES[key]
    cfg = dict(base_cfg)
    detected_ram = _detect_system_ram_mb() if ram_mb is None else max(0, int(ram_mb))
    detected_cgroup = (
        (_CACHED_CGROUP_RAM_MB or 0)
        if (ram_mb is None and cgroup_mb is None)
        else max(0, int(cgroup_mb or 0))
    )
    if detected_cgroup > 0 and (detected_ram == 0 or detected_cgroup < detected_ram):
        detected_ram = detected_cgroup

    if detected_ram > 0:
        if detected_ram < 640:
            cfg["transfers"] = min(cfg["transfers"], 2)
            cfg["checkers"] = min(cfg["checkers"], 4)
            cfg["drive_chunk_size"] = "16M"
            cfg["buffer_size"] = "4M"
        elif detected_ram < 1500:
            cfg["transfers"] = min(cfg["transfers"], 3)
            cfg["checkers"] = min(cfg["checkers"], 6)
            if cfg["drive_chunk_size"] in {"64M", "128M"}:
                cfg["drive_chunk_size"] = "32M"
            if cfg["buffer_size"] == "16M":
                cfg["buffer_size"] = "8M"
        elif detected_ram < 3000:
            cfg["transfers"] = min(cfg["transfers"], 4)
            cfg["checkers"] = min(cfg["checkers"], 8)
            if cfg["drive_chunk_size"] == "128M":
                cfg["drive_chunk_size"] = "64M"
            if cfg["buffer_size"] == "16M":
                cfg["buffer_size"] = "8M"

    capped = any(
        cfg[field] != base_cfg[field]
        for field in ("transfers", "checkers", "drive_chunk_size", "buffer_size")
    )
    cfg["profile"] = key
    cfg["ramMb"] = detected_ram
    cfg["cgroupLimitMb"] = detected_cgroup
    cfg["memoryCapped"] = capped
    return cfg


def _classify_cloud_sync_error(raw_msg: str | None) -> tuple[str, str]:
    """Classify an rclone/Drive error string into (reason_code, reason_label)."""
    text = str(raw_msg or "").strip()
    lower = text.lower()
    if any(tok in lower for tok in ("ratelimitexceeded", "userratelimitexceeded", "too many requests", "429", "pacer")):
        return "rate_limit", "Google 限流"
    if any(tok in lower for tok in ("storagequotaexceeded", "quota exceeded", "insufficient storage", "no space left")):
        return "quota", "云盘空间不足"
    if any(tok in lower for tok in ("401", "invalid_grant", "token expired", "unauthorized", "couldn't find section", "failed to refresh token", "oauth")):
        return "auth", "授权失效"
    if any(tok in lower for tok in ("timeout", "timed out", "eof", "connection reset", "broken pipe", "tls", "no such host", "temporary failure", "network is unreachable", "connection refused")):
        return "network", "网络超时"
    if any(tok in lower for tok in ("404", "not found", "no such file", "directory not found", "doesn't exist")):
        return "not_found", "路径不存在"
    return "other", "同步失败"


def sanitize_cloud_target(raw: str | None) -> str:
    text = str(raw or "").strip().rstrip("/")
    if (
        not text
        or text.startswith("-")
        or ".." in text
        or not CLOUD_TARGET_RE.fullmatch(text)
    ):
        return "gdrive:X_Download"
    return text


ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
FILE_RE = re.compile(
    r"([A-Za-z0-9_]{1,15})_(\d{4}-\d{2}-\d{2})"
    r"(?:[ T]\d{2}[:_-]\d{2}[:_-]\d{2})?_(\d{15,20})_(\d+)\.([A-Za-z0-9]+)"
)
USER_RE = re.compile(r"^[A-Za-z0-9_]{1,15}$")
MONTH_FOLDER_RE = re.compile(r"^\d{4}-\d{2}$")
MEDIA_KEY_RE = re.compile(r"^[A-Za-z0-9_-]{1,120}$")

_FALLBACK_REDACT_PATTERNS = (
    (re.compile(r"(?i)\b(auth_token|ct0)\s*=\s*([^\s;&'\"]+)"), r"\1=[REDACTED]"),
    (re.compile(r"\bcb_[A-Za-z0-9_-]{8,}\b"), "cb_[REDACTED]"),
    (re.compile(r"(?i)\b((?:https?|socks5h?|socks5)://)([^:/\s@]+):([^@/\s]+)@"), r"\1\2:[REDACTED]@"),
)


def _redact_log_text(text: str) -> str:
    """Scrub secrets/credentials via xdl.redact when available, with regex fallback."""
    raw = str(text)
    try:
        from xdl.redact import redact_text  # type: ignore
        return redact_text(raw)
    except Exception:
        pass
    scrubbed = raw
    for pat, repl in _FALLBACK_REDACT_PATTERNS:
        scrubbed = pat.sub(repl, scrubbed)
    return scrubbed


def _parse_drive_user_folder_name(name: str) -> tuple[str, bool]:
    """Parse legacy `username` or new `@username` folder names into (username, is_at_folder)."""
    raw = str(name or "").strip()
    is_at = raw.startswith("@")
    uname = raw[1:] if is_at else raw
    if uname and USER_RE.fullmatch(uname):
        return uname, is_at
    return "", False
VIRTUAL_IFACE_PREFIXES = ("docker", "veth", "br-", "virbr", "cni", "flannel", "tailscale", "wg")
REASON_LABELS = {
    "timeout": "连接超时",
    "network": "网络中断",
    "forbidden": "权限受限",
    "notfound": "文件已删除",
    "disk_full": "磁盘空间不足",
    "account_suspended": "账号已停用",
    "account_not_found": "账号不存在或不可见",
    "config_error": "本地配置错误",
}
NON_RETRYABLE_REASONS = frozenset({"notfound", "account_suspended", "account_not_found"})

_DISK_FULL_RE = re.compile(
    r"(?:"
    r"\berrno\s*28\b|"
    r"\benospc\b|"
    r"no\s+space\s+left(?:\s+on\s+device)?|"
    r"database\s+or\s+disk\s+is\s+full|"
    r"disk\s+(?:is\s+)?full|"
    r"not\s+enough\s+(?:disk\s+)?space|"
    r"out\s+of\s+disk\s+space|"
    r"磁盘空间不足|"
    r"设备空间不足"
    r")",
    re.IGNORECASE,
)
_CONFIG_ERROR_RE = re.compile(
    r"(?:"
    r"cookie\s*文件不存在|"
    r"不支持的浏览器\s*cookie|"
    r"cookies?(?:\.txt)?\s*(?:not\s+found|missing|does\s+not\s+exist)|"
    r"unable\s+to\s+open\s+cookie|"
    r"permission\s+denied|"
    r"operation\s+not\s+permitted|"
    r"read-only\s+file\s+system"
    r")",
    re.IGNORECASE,
)
_SUSPENDED_RE = re.compile(
    r"user\s+is\s+suspended|account\s+(?:is\s+|has\s+been\s+)?suspended|suspended\s+account",
    re.IGNORECASE,
)
_ACCOUNT_NOT_FOUND_RE = re.compile(
    r"requested\s+user\s+could\s+not\s+be\s+found|user\s+(?:not\s+found|does\s+not\s+exist)|account\s+does\s+not\s+exist",
    re.IGNORECASE,
)


def is_disk_full_error(exc_or_text: BaseException | str | None) -> bool:
    """Return True when an exception or log/error message indicates local disk exhaustion (ENOSPC / SQLite full)."""
    if exc_or_text is None:
        return False
    if isinstance(exc_or_text, OSError):
        err_no = getattr(exc_or_text, "errno", None)
        edquot = getattr(errno, "EDQUOT", 122)
        if err_no in {errno.ENOSPC, 28, edquot}:
            return True
    text = str(exc_or_text)
    if "storagequotaexceeded" in text.lower() or "insufficient storage" in text.lower():
        return False
    return bool(_DISK_FULL_RE.search(text))


def is_config_error_text(text: str | None) -> bool:
    """Return True when text describes a local configuration/cookie/filesystem permission error."""
    if not text:
        return False
    return bool(_CONFIG_ERROR_RE.search(str(text)))


def is_failure_retryable(failure: dict, max_retries: int) -> bool:
    """Return True when a failure record can be retried."""
    if failure.get("status") != "failed":
        return False
    reason = str(failure.get("reason") or "")
    if reason in NON_RETRYABLE_REASONS:
        return False
    if reason == "disk_full":
        return True
    return int(failure.get("tries", 1)) < max(1, int(max_retries or 3))


def compute_disk_thresholds(total_bytes: int, settings: dict | None = None) -> tuple[int, int]:
    """Return (reserve_bytes, resume_bytes) enforcing at least max(3 GiB, 10% total disk)."""
    cfg = settings or {}
    try:
        reserve_gb = max(DISK_RESERVE_MIN_GB, float(cfg.get("diskReserveGb") or DISK_RESERVE_MIN_GB))
    except (TypeError, ValueError):
        reserve_gb = DISK_RESERVE_MIN_GB
    try:
        reserve_pct = max(DISK_RESERVE_MIN_PERCENT, int(cfg.get("diskReservePercent") or DISK_RESERVE_MIN_PERCENT))
    except (TypeError, ValueError):
        reserve_pct = DISK_RESERVE_MIN_PERCENT
    total = max(0, int(total_bytes or 0))
    min_gb_bytes = int(reserve_gb * (1024 ** 3))
    pct_bytes = int(total * (reserve_pct / 100.0)) if total > 0 else 0
    reserve_bytes = max(min_gb_bytes, pct_bytes)
    if total > reserve_bytes:
        hysteresis = min(DISK_RESUME_HYSTERESIS_BYTES, max(0, (total - reserve_bytes) // 8))
    else:
        hysteresis = DISK_RESUME_HYSTERESIS_BYTES
    resume_bytes = reserve_bytes + hysteresis
    return reserve_bytes, resume_bytes
SHORTCUT_DURATION_OPTIONS = [
    "不限时长",
    "≤ 1 分钟",
    "≤ 3 分钟",
    "≤ 5 分钟",
    "≤ 10 分钟",
    "自定义时长",
]
SHORTCUT_RESERVED_PATHS = {
    "home", "explore", "notifications", "messages", "i", "search",
    "settings", "compose", "login", "signup", "tos", "privacy",
    "hashtag", "intent", "share", "account", "download", "about",
}
SHORTCUT_X_HOSTS = {
    "x.com", "www.x.com", "mobile.x.com",
    "twitter.com", "www.twitter.com", "mobile.twitter.com",
    "fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com",
}


def clean_line(line: str) -> str:
    return ANSI_RE.sub("", line).replace("\r", "").strip()


def _parse_range_header(range_header: str | None, size: int) -> tuple[str, int, int]:
    """Parse an HTTP Range header for a resource of `size` bytes.

    Returns ("none" | "partial" | "invalid", start, end).
    """
    if not range_header or size <= 0:
        return ("none", 0, max(0, size - 1))
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
    if not match:
        return ("none", 0, size - 1)
    raw_start, raw_end = match.group(1), match.group(2)
    if raw_start == "" and raw_end == "":
        return ("invalid", 0, 0)
    if raw_start == "":
        suffix_len = int(raw_end)
        if suffix_len <= 0:
            return ("invalid", 0, 0)
        start = max(0, size - suffix_len)
        end = size - 1
    else:
        start = int(raw_start)
        end = min(size - 1, int(raw_end)) if raw_end else size - 1
    if start > end or start >= size:
        return ("invalid", 0, 0)
    return ("partial", start, end)


def _upgrade_drive_thumb_url(url: str | None) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    return re.sub(r"=s\d+(?=$|-)", "=s480", text)


def _extract_drive_folder_id(url: str | None) -> str:
    text = str(url or "")
    if "/folders/" not in text:
        return ""
    fid = text.split("/folders/", 1)[1].split("?", 1)[0].strip("/")
    if fid and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", fid):
        return fid
    return ""


def _escape_drive_query(value: str) -> str:
    return str(value).replace("\\", "\\\\").replace("'", "\\'")


def _coerce_json_response(resp) -> dict | list | None:
    if resp is None:
        return None
    if isinstance(resp, (dict, list)):
        return resp
    if isinstance(resp, (bytes, str)):
        text = resp.decode("utf-8", errors="replace") if isinstance(resp, bytes) else resp
        return json.loads(text) if text.strip() else {}
    if hasattr(resp, "read"):
        with resp:
            raw = resp.read()
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))
    return None


def _current_traffic_period(reset_day: int, now: datetime | None = None) -> tuple[str, str]:
    """Return (period_start_YYYY_MM_DD, next_reset_YYYY_MM_DD) for billing reset_day (1..28)."""
    r_day = max(1, min(28, int(reset_day or 1)))
    today = (now or datetime.now()).date()
    if today.day >= r_day:
        period_start = today.replace(day=r_day)
        if today.month == 12:
            next_reset = date(today.year + 1, 1, r_day)
        else:
            next_reset = date(today.year, today.month + 1, r_day)
    else:
        next_reset = today.replace(day=r_day)
        if today.month == 1:
            period_start = date(today.year - 1, 12, r_day)
        else:
            period_start = date(today.year, today.month - 1, r_day)
    return (period_start.strftime("%Y-%m-%d"), next_reset.strftime("%Y-%m-%d"))


def _parse_proc_net_dev_text(text: str) -> tuple[int, int, str] | None:
    """Parse /proc/net/dev contents, summing non-virtual NIC rx/tx bytes."""
    total_rx = 0
    total_tx = 0
    ifaces: list[str] = []
    for line in str(text or "").splitlines():
        if ":" not in line:
            continue
        iface_raw, rest = line.split(":", 1)
        iface = iface_raw.strip()
        if not iface or iface == "lo" or iface.startswith(VIRTUAL_IFACE_PREFIXES):
            continue
        fields = rest.split()
        if len(fields) < 9:
            continue
        try:
            rx = int(fields[0])
            tx = int(fields[8])
        except ValueError:
            continue
        total_rx += max(0, rx)
        total_tx += max(0, tx)
        ifaces.append(iface)
    if not ifaces:
        return None
    return (total_rx, total_tx, ",".join(ifaces))


def _read_linux_proc_net_dev(proc_path: Path = Path("/proc/net/dev")) -> tuple[int, int, str] | None:
    try:
        if not proc_path.is_file():
            return None
        return _parse_proc_net_dev_text(proc_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None


def human_size(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "—"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.0f} KB"
    if num_bytes < 1024 * 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.1f} MB"
    return f"{num_bytes / (1024 * 1024 * 1024):.2f} GB"


def effective_max_duration(settings: dict) -> int:
    """Return active max video duration in seconds, or 0 when disabled/images-only."""
    if xdl.normalize_media_type(settings.get("mediaType")) == "images":
        return 0
    if not settings.get("durationFilterEnabled"):
        return 0
    return max(5, min(7200, int(settings.get("maxVideoDuration") or 60)))


def describe_filter(settings: dict) -> str:
    """Return human-readable label describing the active media & duration filter."""
    media_type = xdl.normalize_media_type(settings.get("mediaType"))
    max_dur = effective_max_duration(settings)
    if media_type == "images":
        return "仅图片"
    if media_type == "videos" and max_dur > 0:
        return f"仅视频 · ≤ {xdl.format_duration(max_dur)}"
    if media_type == "videos":
        return "仅视频"
    if max_dur > 0:
        return f"视频 ≤ {xdl.format_duration(max_dur)}"
    return ""


def classify_log_line(line: str) -> str:
    stripped = line.strip()
    if stripped.startswith("#"):
        return "skip"
    low = stripped.lower()
    if any(token in low for token in ("error", "failed", "exception", "traceback")) or "失败" in stripped:
        return "error"
    if "warning" in low or "warn" in low or "警告" in stripped:
        return "warn"
    if FILE_RE.search(stripped) or stripped.lower().endswith(
        (".mp4", ".webm", ".m4v", ".mov", ".jpg", ".jpeg", ".png", ".gif", ".webp")
    ):
        return "ok"
    return "info"


def is_user_media_file(path: Path, user: str, flat: bool) -> bool:
    if not path.is_file() or path.suffix.lower() in {".part", ".tmp"}:
        return False
    if not flat:
        return True
    return path.name.lower().startswith(f"{user.lower()}_")


def count_files(directory: Path, user: str | None = None, flat: bool = False) -> int:
    try:
        if flat and user:
            return sum(
                1 for path in directory.iterdir()
                if is_user_media_file(path, user, flat=True)
            )
        return sum(
            1 for path in directory.rglob("*")
            if path.is_file() and path.suffix.lower() not in {".part", ".tmp"}
        )
    except OSError:
        return 0


def recent_files(directory: Path, limit: int = 6, user: str | None = None, flat: bool = False) -> list[dict]:
    try:
        if flat and user:
            files = [
                path for path in directory.iterdir()
                if is_user_media_file(path, user, flat=True)
            ]
        else:
            files = [
                path for path in directory.rglob("*")
                if path.is_file() and path.suffix.lower() not in {".part", ".tmp"}
            ]
    except OSError:
        return []
    entries = []
    for path in files:
        try:
            entries.append((path.stat().st_mtime, path))
        except OSError:
            pass
    entries.sort(reverse=True)
    result = []
    for _, path in entries[:limit]:
        try:
            size = human_size(path.stat().st_size)
        except OSError:
            size = "—"
        result.append({"name": path.name, "size": size})
    return result


def classify_reason(lines: list[str]) -> tuple[str, str]:
    text = "\n".join(lines)
    low = text.lower()
    error_lines = [
        line for line in lines
        if (
            "error" in line.lower()
            or "failed" in line.lower()
            or is_disk_full_error(line)
            or is_config_error_text(line)
        )
        and "Failed to download" not in line
    ]
    note = clean_line(error_lines[-1])[:260] if error_lines else ""
    if is_disk_full_error(text):
        return "disk_full", note
    if is_config_error_text(text):
        return "config_error", note
    if _SUSPENDED_RE.search(text):
        return "account_suspended", note
    if _ACCOUNT_NOT_FOUND_RE.search(text):
        return "account_not_found", note
    if re.search(r"\b(?:404|410)\b|not\s*found|notfound|gone|deleted", low):
        return "notfound", note
    if re.search(r"\b(?:401|403)\b|forbidden|unauthorized|age[-\s]?restricted|private|protected", low):
        return "forbidden", note
    if re.search(r"timed?\s*out|timeout|read timeout|connect timeout", low):
        return "timeout", note
    return "network", note


def parse_failures(
    text: str,
    username: str,
    output_dir: str,
    returncode: int,
    flat: bool = False,
) -> list[dict]:
    """Turn gallery-dl's log into file-level failure records."""
    lines = [clean_line(line) for line in text.splitlines() if clean_line(line)]
    failures: list[dict] = []
    seen: set[str] = set()
    for index, line in enumerate(lines):
        match = re.search(r"Failed to download (.+)$", line)
        if not match:
            continue
        raw = match.group(1).strip().strip('"')
        if "://" in raw:
            name = raw.rsplit("/", 1)[-1].split("?", 1)[0]
        else:
            name = Path(raw).name
        if not name or name in seen:
            continue
        seen.add(name)
        reason, note = classify_reason(lines[max(0, index - 12):index + 1])
        file_match = FILE_RE.search(name)
        tweet_id = file_match.group(3) if file_match else None
        path = (Path(output_dir) / name) if flat else (Path(output_dir) / username / name)
        size = "—"
        try:
            if path.exists():
                size = human_size(path.stat().st_size)
        except OSError:
            pass
        failures.append({
            "user": username,
            "name": name,
            "reason": reason,
            "note": _redact_log_text(note or REASON_LABELS.get(reason, reason)),
            "tweetId": tweet_id,
            "size": size,
        })

    if not failures and returncode != 0:
        reason, note = classify_reason(lines[-50:])
        failures.append({
            "user": username,
            "name": f"@{username} 账号级失败",
            "reason": reason,
            "note": _redact_log_text(note or REASON_LABELS.get(reason, reason)),
            "tweetId": None,
            "size": "—",
        })
    return failures


def _prepare_gallery_config(config_path: Path, config: dict, proxy: str | None) -> bool:
    """Place credentialed proxy inside config JSON and write config_path with 0600 permissions."""
    proxy_has_creds = bool(proxy and "@" in str(proxy))
    if proxy_has_creds:
        config.setdefault("extractor", {})["proxy"] = proxy
        config.setdefault("downloader", {})["proxy"] = proxy
    payload = json.dumps(config, indent=2, ensure_ascii=False)
    fd = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
    finally:
        try:
            os.chmod(config_path, 0o600)
        except OSError:
            pass
    return proxy_has_creds


def _run_tk_dialog(script: str) -> str | None:
    """Run a native Tk file/folder dialog in an isolated subprocess."""
    try:
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    chosen = (result.stdout or "").strip()
    return str(Path(chosen)) if chosen else None


def pick_folder_dialog(initial_dir: str = "") -> str | None:
    safe_init = json.dumps(initial_dir or str(Path.home()))
    script = (
        "import tkinter as tk\n"
        "from tkinter import filedialog\n"
        "from pathlib import Path\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        f"init_dir = {safe_init}\n"
        "kw = {'title': '选择 XDL 下载目录'}\n"
        "if Path(init_dir).is_dir(): kw['initialdir'] = init_dir\n"
        "picked = filedialog.askdirectory(**kw)\n"
        "root.destroy()\n"
        "if picked: print(picked)\n"
    )
    return _run_tk_dialog(script)


def pick_file_dialog(initial_path: str = "") -> str | None:
    safe_init = json.dumps(initial_path or "")
    script = (
        "import tkinter as tk\n"
        "from tkinter import filedialog\n"
        "from pathlib import Path\n"
        "root = tk.Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        f"p = Path({safe_init}) if {safe_init} else Path.home()\n"
        "init_dir = str(p.parent if p.is_file() or not p.is_dir() else p)\n"
        "kw = {'title': '选择 cookies.txt 文件', 'filetypes': [('Cookie 文件', '*.txt'), ('所有文件', '*.*')]}\n"
        "if Path(init_dir).is_dir(): kw['initialdir'] = init_dir\n"
        "picked = filedialog.askopenfilename(**kw)\n"
        "root.destroy()\n"
        "if picked: print(picked)\n"
    )
    return _run_tk_dialog(script)


def detect_lan_ip() -> str | None:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(0.3)
            sock.connect(("8.8.8.8", 80))
            ip = sock.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        return None
    return None


def detect_running_instance(port: int) -> dict | None:
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/health", method="GET")
        with urllib.request.urlopen(req, timeout=0.45) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            if isinstance(data, dict) and data.get("app") == "xdl-web":
                return data
    except Exception:
        return None
    return None


def _strip_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def _extract_cmd_user(token: str) -> str | None:
    raw = token.strip().lstrip("@")
    if not raw:
        return None
    match = re.match(
        r"^(?:https?://)?(?:www\.)?(?:x\.com|twitter\.com)/([A-Za-z0-9_]{1,15})(?:[/?#].*)?$",
        raw,
        re.I,
    )
    if match:
        return match.group(1)
    if USER_RE.fullmatch(raw):
        return raw
    return None


def _resolve_proxy_from_settings(settings: dict) -> tuple[str | None, str]:
    """Resolve (proxy_addr, proxy_mode) from current settings."""
    mode = str(settings.get("proxyMode") or "off").lower()
    proxy = None
    if mode == "manual":
        proxy = settings.get("proxyAddr")
    elif mode == "auto" and xdl.default_proxy_available():
        proxy = xdl.DEFAULT_PROXY
    return (proxy or None), mode


def _expand_short_url(url: str, *, proxy: str | None = None, proxy_mode: str = "off") -> str:
    """Resolve shortener links such as https://t.co/... to their canonical destination."""
    if proxy and str(proxy).lower().startswith(("http://", "https://")):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    elif proxy_mode == "off":
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener()
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"},
                method=method,
            )
            with opener.open(req, timeout=5) as resp:
                resolved = str(resp.geturl() or "").strip()
                if resolved:
                    return resolved
        except urllib.error.HTTPError as exc:
            resolved = str(exc.geturl() or "").strip()
            if resolved and resolved != url:
                return resolved
            if method == "HEAD" and exc.code in {403, 405, 501}:
                continue
            break
        except Exception:
            break
    return url


def _parse_shortcut_input(raw: str, *, proxy: str | None = None, proxy_mode: str = "off") -> dict:
    """Extract and classify an X/Twitter profile URL, tweet URL, or @username."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("未收到链接或博主用户名")

    url_match = re.search(r"https?://\S+", text, re.I)
    if url_match:
        url = url_match.group(0).rstrip(".,!?;:)]}>\"'。，！？、")
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if host in {"t.co", "www.t.co"}:
            url = _expand_short_url(url, proxy=proxy, proxy_mode=proxy_mode)
            parsed = urlparse(url)
            host = (parsed.hostname or "").lower()
        if host not in SHORTCUT_X_HOSTS:
            raise ValueError("请分享 X / Twitter 推文或博主主页链接")
        path = re.sub(r"/+$", "", parsed.path or "")
        tweet_match = re.fullmatch(
            r"/(?:([A-Za-z0-9_]{1,15})|i(?:/web)?)/status(?:es)?/(\d{5,25})(?:/.*)?",
            path,
            re.I,
        )
        if tweet_match:
            url_user = tweet_match.group(1) or ""
            tweet_id = tweet_match.group(2)
            canonical_user = url_user or "i"
            return {
                "kind": "tweet",
                "url": f"https://x.com/{canonical_user}/status/{tweet_id}",
                "urlUser": None if url_user.lower() in SHORTCUT_RESERVED_PATHS else (url_user or None),
                "tweetId": tweet_id,
            }
        profile_match = re.fullmatch(
            r"/([A-Za-z0-9_]{1,15})(?:/(?:media|likes|with_replies|highlights|header_photo|photo)?)?",
            path,
            re.I,
        )
        if profile_match:
            user = profile_match.group(1)
            if user.lower() not in SHORTCUT_RESERVED_PATHS:
                return {
                    "kind": "account",
                    "url": f"https://x.com/{user}",
                    "targetUser": user,
                }
        raise ValueError("未识别到有效的 X 推文或博主主页链接")

    bare = text.lstrip("@").strip()
    if USER_RE.fullmatch(bare) and bare.lower() not in SHORTCUT_RESERVED_PATHS:
        return {
            "kind": "account",
            "url": f"https://x.com/{bare}",
            "targetUser": bare,
        }
    raise ValueError("未识别到有效的 X / Twitter 推文或博主链接")


def _parse_shortcut_duration(choice: str | None, custom: str | None = None) -> tuple[bool, int]:
    """Parse Shortcut duration picker labels or custom text into (enabled, seconds)."""
    raw_choice = str(choice or "").strip()
    raw_custom = str(custom or "").strip()
    presets = {
        "": (False, 0),
        "不限时长": (False, 0),
        "不限": (False, 0),
        "0": (False, 0),
        "off": (False, 0),
        "none": (False, 0),
        "unlimited": (False, 0),
        "≤ 1 分钟": (True, 60),
        "≤1分钟": (True, 60),
        "1分钟": (True, 60),
        "≤ 3 分钟": (True, 180),
        "≤3分钟": (True, 180),
        "3分钟": (True, 180),
        "≤ 5 分钟": (True, 300),
        "≤5分钟": (True, 300),
        "5分钟": (True, 300),
        "≤ 10 分钟": (True, 600),
        "≤10分钟": (True, 600),
        "10分钟": (True, 600),
    }
    low_choice = raw_choice.lower()
    if low_choice in presets:
        return presets[low_choice]

    candidate = (
        raw_custom
        if raw_choice in {"自定义时长", "自定义"} or low_choice == "custom"
        else raw_choice
    ).strip()
    if not candidate or candidate.lower() in {"0", "off", "none", "不限", "不限时长", "unlimited"}:
        return (False, 0)

    normalized = candidate.replace("：", ":")
    normalized = re.sub(r"^[≤<=<\s]+", "", normalized)
    normalized = (
        normalized.replace("小时", "h")
        .replace("分钟", "m")
        .replace("分", "m")
        .replace("秒钟", "s")
        .replace("秒", "s")
    )
    secs = xdl.parse_duration_seconds(normalized)
    if secs <= 0:
        return (False, 0)
    return (True, max(5, min(7200, secs)))


class AppState:
    def __init__(
        self,
        state_file: Path = STATE_FILE,
        cloud_mode: bool | None = None,
        require_auth: bool | None = None,
        idle_timeout: int = 0,
        start_background: bool = True,
    ):
        self.lock = threading.RLock()
        self.cloud_mode = CLOUD_MODE_ENV if cloud_mode is None else bool(cloud_mode)
        self.auth_required = bool(self.cloud_mode or require_auth)
        self.auth = xdl_auth.AuthManager(AUTH_FILE, AUTH_DB_FILE)
        self.state_file = Path(state_file)
        self.queue: list[dict] = []
        self.failures: list[dict] = []
        self.settings = self.default_settings()
        self.next_id = 1
        self.next_failure_id = 1
        self.running = False
        self.paused = False
        self.round = 1
        self.round_summary = None
        self.round_stats = {"ok": 0, "failed": 0, "files": 0, "skipped": 0}
        self.started_at = None
        self.elapsed_base = 0
        self.processes: dict[int, subprocess.Popen] = {}
        self.log_entries: collections.deque = collections.deque(maxlen=3000)
        self.log_seq = 0
        self.cmd_history: list[str] = []
        self._proxy_checked = 0.0
        self._proxy_online = False
        self._rclone_checked = 0.0
        self._rclone_conf_mtime_ns = -1
        self._rclone_info = {"installed": False, "configured": False, "remotes": []}
        self.cloud_sync_lock = threading.Lock()
        self.cloud_syncing = False
        self._pending_cloud_users: set[str] = set()
        self._cloud_dispatch_active = False
        self.cloud_last_sync = {
            "at": None,
            "status": "idle",
            "summary": "",
            "files": 0,
            "error": None,
        }
        self.cloud_sync_failures: list[dict] = []
        self.next_cloud_failure_id: int = 1
        self.cloud_sync_progress: dict = self._idle_cloud_progress()
        self._cloud_sync_proc: subprocess.Popen | None = None
        self._cloud_sync_cancel_event = threading.Event()
        self.cloud_folder_url: str = ""
        self.cloud_folder_target: str = ""
        self.cloud_user_folders: dict[str, str] = {}
        self._cloud_at_user_folders: set[str] = set()
        self.cloud_quota: dict | None = None
        self.traffic_state: dict = self._default_traffic_state()
        self._traffic_sampled_mono: float = 0.0
        self.idle_timeout = max(0, int(idle_timeout))
        self.last_activity = time.monotonic()
        self.stop = threading.Event()
        self.dirty = threading.Event()
        self.allow_window_close = False
        self.gdl_version = "未检测到"
        self.store_ready = False
        self.server_url = ""
        self.lan_url: str | None = None
        self.store_summary = {
            "media": 0,
            "tweets": 0,
            "bytes": 0,
            "users": 0,
            "archive": str(xdl.ARCHIVE_FILE),
        }
        self.backfilled: set[str] = set()
        self.backfill_lock = threading.Lock()
        self.thumb_backfill_lock = threading.Lock()
        self.thumb_backfilling = False
        self._shortcut_inspect_cache: dict[str, tuple[float, dict]] = {}
        self.disk_paused: bool = False
        self.disk_pause_reason: str = ""
        self.disk_pause_at: str | None = None
        self._disk_resume_was_running: bool = False
        self._last_disk_check_mono: float = 0.0
        self._last_disk_sync_trigger_mono: float = 0.0
        self._last_stage_sync_mono: float = 0.0
        self._stage_sync_dispatch_active: bool = False
        self._state_save_error: str | None = None
        self._last_save_err_log_mono: float = 0.0
        self._storage_usage_cache: tuple[float, dict] = (0.0, {})
        self._worker_nodes_cache: tuple[float, tuple[str, bool], dict] = (0.0, ("", False), {})
        self._worker_nodes_lock = threading.Lock()
        self.db_health: dict = {"ok": True, "checkedAt": "", "databases": {}}
        self.load()
        self.add_log("info", "XDL Web 工作台已就绪，支持 CLI 命令、实时日志与视频时长过滤")
        if start_background:
            threading.Thread(target=self._saver_loop, daemon=True).start()
            threading.Thread(target=self._scheduler_loop, daemon=True).start()
            threading.Thread(target=self._probe_gallery_dl, daemon=True).start()
            threading.Thread(target=self._prepare_store, daemon=True).start()
            if self.idle_timeout > 0:
                threading.Thread(target=self._idle_watch_loop, daemon=True).start()

    def default_settings(self) -> dict:
        cookies = xdl.find_cookies_file()
        default_cookies = str(xdl.XDL_HOME / "cookies.txt") if self.cloud_mode else (cookies or str(Path.home() / "Downloads" / "cookies.txt"))
        return {
            "output": xdl.DEFAULT_OUTPUT_DIR,
            "cookies": cookies or default_cookies,
            "cookiesSource": "file",
            "cookiesBrowser": "chrome",
            "proxyMode": "off" if self.cloud_mode else "auto",
            "proxyAddr": xdl.DEFAULT_PROXY,
            "limit": 0,
            "concurrency": 2,
            "mediaOnly": True,
            "maxRetries": 3,
            "autoRetry": False,
            "incremental": True,
            "stopAfterSkips": xdl.DEFAULT_STOP_AFTER_SKIPS,
            "mediaType": "all",
            "durationFilterEnabled": False,
            "maxVideoDuration": 60,
            "layout": "per-user",
            "cloudSyncEnabled": False,
            "cloudSyncDeleteLocal": True,
            "cloudSyncTarget": "gdrive:X_Download",
            "cloudSyncProfile": "balanced",
            "diskReserveGb": DISK_RESERVE_MIN_GB,
            "diskReservePercent": DISK_RESERVE_MIN_PERCENT,
            "trafficQuotaGb": 1024.0,
            "trafficDirection": "outbound",
            "trafficResetDay": 1,
        }

    def _sanitize_settings_locked(self) -> None:
        s = self.settings
        s["limit"] = max(0, min(10000, int(s.get("limit") or 0)))
        s["concurrency"] = max(1, min(5, int(s.get("concurrency") or 2)))
        s["maxRetries"] = max(1, min(5, int(s.get("maxRetries") or 3)))
        s["mediaOnly"] = bool(s.get("mediaOnly", True))
        s["autoRetry"] = bool(s.get("autoRetry", False))
        s["incremental"] = bool(s.get("incremental", True))
        s["stopAfterSkips"] = max(0, min(500, int(s.get("stopAfterSkips") or 0)))
        s["mediaType"] = xdl.normalize_media_type(s.get("mediaType"))
        s["durationFilterEnabled"] = bool(s.get("durationFilterEnabled", False))
        raw_dur = int(s.get("maxVideoDuration") or 60)
        s["maxVideoDuration"] = max(5, min(7200, raw_dur))
        source = str(s.get("cookiesSource") or "file").lower()
        s["cookiesSource"] = "browser" if source == "browser" else "file"
        browser = str(s.get("cookiesBrowser") or "chrome").lower()
        s["cookiesBrowser"] = browser if browser in xdl.SUPPORTED_BROWSERS else "chrome"
        proxy_mode = str(s.get("proxyMode") or ("off" if self.cloud_mode else "auto")).lower()
        s["proxyMode"] = proxy_mode if proxy_mode in {"auto", "manual", "off"} else ("off" if self.cloud_mode else "auto")
        layout = str(s.get("layout") or "per-user").lower()
        s["layout"] = "flat" if layout == "flat" else "per-user"
        s["cloudSyncEnabled"] = bool(s.get("cloudSyncEnabled", False))
        s["cloudSyncDeleteLocal"] = bool(s.get("cloudSyncDeleteLocal", True))
        s["cloudSyncTarget"] = sanitize_cloud_target(s.get("cloudSyncTarget"))
        prof = str(s.get("cloudSyncProfile") or "balanced").strip().lower()
        s["cloudSyncProfile"] = prof if prof in CLOUD_SYNC_PROFILES else "balanced"
        try:
            dr_gb = float(s.get("diskReserveGb") if s.get("diskReserveGb") is not None else DISK_RESERVE_MIN_GB)
            if dr_gb != dr_gb:
                dr_gb = DISK_RESERVE_MIN_GB
        except (TypeError, ValueError):
            dr_gb = DISK_RESERVE_MIN_GB
        s["diskReserveGb"] = round(max(DISK_RESERVE_MIN_GB, min(500.0, dr_gb)), 1)
        try:
            dr_pct = int(s.get("diskReservePercent") if s.get("diskReservePercent") is not None else DISK_RESERVE_MIN_PERCENT)
        except (TypeError, ValueError):
            dr_pct = DISK_RESERVE_MIN_PERCENT
        s["diskReservePercent"] = max(DISK_RESERVE_MIN_PERCENT, min(50, dr_pct))
        try:
            q_gb = float(s.get("trafficQuotaGb") if s.get("trafficQuotaGb") is not None else 1024.0)
            if q_gb != q_gb:
                q_gb = 1024.0
        except (TypeError, ValueError):
            q_gb = 1024.0
        s["trafficQuotaGb"] = round(max(1.0, min(100000.0, q_gb)), 2)
        t_dir = str(s.get("trafficDirection") or "outbound").strip().lower()
        s["trafficDirection"] = "total" if t_dir == "total" else "outbound"
        try:
            r_day = int(s.get("trafficResetDay") or 1)
        except (TypeError, ValueError):
            r_day = 1
        s["trafficResetDay"] = max(1, min(28, r_day))
        if self.cloud_mode:
            s["output"] = str(Path(xdl.DEFAULT_OUTPUT_DIR).resolve())
            s["cookies"] = str((xdl.XDL_HOME / "cookies.txt").resolve())
            s["cookiesSource"] = "file"

    @staticmethod
    def _current_traffic_period(reset_day: int, now: datetime | None = None) -> tuple[str, str]:
        return _current_traffic_period(reset_day, now=now)

    @staticmethod
    def _read_linux_proc_net_dev() -> tuple[int, int, str] | None:
        return _read_linux_proc_net_dev()

    def _default_traffic_state(self) -> dict:
        reset_day = int((getattr(self, "settings", None) or {}).get("trafficResetDay") or 1)
        period_start, _ = self._current_traffic_period(reset_day)
        return {
            "periodKey": period_start,
            "txAccumBytes": 0,
            "rxAccumBytes": 0,
            "offsetBytes": 0,
            "appStreamBytes": 0,
            "lastProcTx": 0,
            "lastProcRx": 0,
            "iface": "",
            "source": "",
            "updatedAt": "",
        }

    def load(self) -> None:
        raw_text: str | None = None
        if self.state_file.exists():
            try:
                raw_text = self.state_file.read_text(encoding="utf-8")
                data = json.loads(raw_text)
            except Exception:
                data = None
        else:
            data = None
        if not isinstance(data, dict):
            bak_file = self.state_file.with_suffix(".json.bak")
            if bak_file.exists():
                try:
                    data = json.loads(bak_file.read_text(encoding="utf-8"))
                except Exception:
                    data = None
        if not isinstance(data, dict):
            return
        self.settings.update(data.get("settings") or {})
        self._sanitize_settings_locked()
        self.queue = data.get("queue") if isinstance(data.get("queue"), list) else []
        self.failures = data.get("failures") if isinstance(data.get("failures"), list) else []
        self.next_id = int(data.get("nextId") or 1)
        self.next_failure_id = int(data.get("nextFailureId") or 1)
        self.round = int(data.get("round") or 1)
        self.round_summary = data.get("roundSummary")
        history = data.get("cmdHistory")
        if isinstance(history, list):
            self.cmd_history = [str(item) for item in history if str(item).strip()][-50:]
        last_sync = data.get("cloudLastSync")
        if isinstance(last_sync, dict):
            self.cloud_last_sync.update(last_sync)
        raw_cfails = data.get("cloudSyncFailures")
        if isinstance(raw_cfails, list):
            self.cloud_sync_failures = [
                dict(entry)
                for entry in raw_cfails[-CLOUD_SYNC_FAILURES_MAX:]
                if isinstance(entry, dict) and entry.get("filename")
            ]
        max_cfid = max(
            (int(entry.get("id") or 0) for entry in self.cloud_sync_failures),
            default=0,
        )
        self.next_cloud_failure_id = max(
            int(data.get("nextCloudFailureId") or 1),
            max_cfid + 1,
        )
        if isinstance(data.get("cloudFolderUrl"), str):
            self.cloud_folder_url = data["cloudFolderUrl"].strip()
        if isinstance(data.get("cloudFolderTarget"), str):
            self.cloud_folder_target = data["cloudFolderTarget"].strip()
        if isinstance(data.get("cloudUserFolders"), dict):
            self.cloud_user_folders = {
                str(k).lower(): str(v)
                for k, v in data["cloudUserFolders"].items()
                if k and v
            }
        if isinstance(data.get("cloudQuota"), dict):
            self.cloud_quota = dict(data["cloudQuota"])
        if isinstance(data.get("traffic"), dict):
            raw_t = data["traffic"]
            base_t = self._default_traffic_state()
            for int_k in (
                "txAccumBytes",
                "rxAccumBytes",
                "offsetBytes",
                "appStreamBytes",
                "lastProcTx",
                "lastProcRx",
            ):
                if int_k in raw_t:
                    try:
                        base_t[int_k] = int(raw_t[int_k] or 0)
                    except (TypeError, ValueError):
                        pass
            for str_k in ("periodKey", "iface", "source", "updatedAt"):
                if isinstance(raw_t.get(str_k), str) and raw_t.get(str_k):
                    base_t[str_k] = raw_t[str_k].strip()
            self.traffic_state = base_t
        for item in self.queue:
            if item.get("status") in {"active", "waiting"}:
                item["status"] = "paused"
            item.pop("retryFailureIds", None)
        for failure in self.failures:
            if failure.get("status") == "queued":
                failure["status"] = "failed"
        self.disk_paused = bool(data.get("diskPaused", False))
        self.disk_pause_reason = str(data.get("diskPauseReason") or "")
        self.disk_pause_at = data.get("diskPauseAt")
        self._disk_resume_was_running = bool(data.get("diskResumeWasRunning", False))
        migrated = self._migrate_loaded_state_locked()
        if migrated:
            info = self._get_disk_usage_info()
            if not info.get("lowSpace") and raw_text is not None:
                try:
                    bak_path = self.state_file.with_suffix(".json.bak")
                    bak_path.write_text(raw_text, encoding="utf-8")
                except OSError:
                    pass
            self.save()

    def _sync_round_summary_locked(self) -> None:
        if not isinstance(self.round_summary, dict):
            return
        pending = [
            f for f in self.failures
            if f.get("status") in {"failed", "queued"}
        ]
        retryable = [
            f for f in pending
            if is_failure_retryable(f, self.settings.get("maxRetries", 3))
        ]
        self.round_summary["failedFiles"] = len(pending)
        self.round_summary["retryable"] = len(retryable)

    def _migrate_loaded_state_locked(self) -> dict[str, int]:
        """Safely migrate legacy failure classifications and backfill missing disk_full records."""
        counts = {
            "disk_full": 0,
            "config_error": 0,
            "account_suspended": 0,
            "account_not_found": 0,
            "backfilled_disk_full": 0,
        }
        changed = False
        for failure in self.failures:
            reason = str(failure.get("reason") or "")
            note = str(failure.get("note") or "")
            if reason == "forbidden" and is_disk_full_error(note):
                failure["reason"] = "disk_full"
                if int(failure.get("tries") or 0) != 0:
                    failure["tries"] = 0
                counts["disk_full"] += 1
                changed = True
            elif reason == "forbidden" and is_config_error_text(note):
                failure["reason"] = "config_error"
                counts["config_error"] += 1
                changed = True
            elif reason == "notfound":
                if _SUSPENDED_RE.search(note):
                    failure["reason"] = "account_suspended"
                    counts["account_suspended"] += 1
                    changed = True
                elif _ACCOUNT_NOT_FOUND_RE.search(note):
                    failure["reason"] = "account_not_found"
                    counts["account_not_found"] += 1
                    changed = True

        for item in self.queue:
            item_err = str(item.get("error") or "")
            if item.get("status") == "failed" and is_disk_full_error(item_err):
                has_disk_failure = any(
                    f.get("ownerId") == item.get("id")
                    and f.get("status") != "done"
                    and f.get("reason") == "disk_full"
                    for f in self.failures
                )
                if not has_disk_failure:
                    self._add_failure_locked(
                        item,
                        {
                            "name": f"@{item.get('user', '')} 账号级失败",
                            "reason": "disk_full",
                            "note": _redact_log_text(item_err),
                            "tweetId": None,
                            "size": "—",
                        },
                    )
                    counts["backfilled_disk_full"] += 1
                    changed = True
                if not item.get("resumeFullScan"):
                    item["resumeFullScan"] = True
                    changed = True
            new_fc = len(self._pending_for(item.get("id")))
            if item.get("failedCount") != new_fc:
                item["failedCount"] = new_fc
                changed = True

        if changed:
            self._sync_round_summary_locked()
            self.add_log(
                "info",
                "状态迁移完成："
                f"disk_full={counts['disk_full']} (+补录 {counts['backfilled_disk_full']}), "
                f"account_suspended={counts['account_suspended']}, "
                f"account_not_found={counts['account_not_found']}, "
                f"config_error={counts['config_error']}",
            )
            return counts
        return {}

    def touch_activity(self) -> None:
        self.last_activity = time.monotonic()

    def _is_work_active(self) -> bool:
        with self.lock:
            if self.cloud_syncing:
                return True
            if self.disk_paused and self._disk_resume_was_running:
                return True
            if any(proc.poll() is None for proc in self.processes.values()):
                return True
            if any(item.get("status") == "active" for item in self.queue):
                return True
            if self.running and not self.paused and any(item.get("status") == "waiting" for item in self.queue):
                return True
            return False

    def _idle_watch_loop(self) -> None:
        while not self.stop.wait(5.0):
            if self._is_work_active():
                self.touch_activity()
                continue
            if self.idle_timeout > 0 and (time.monotonic() - self.last_activity) >= self.idle_timeout:
                mins = max(1, round(self.idle_timeout / 60))
                self.add_log("info", f"已连续 {mins} 分钟无操作变化，服务自动休眠以释放内存")
                self.save()
                self.stop.set()
                break

    def add_log(self, level: str, text: str, user: str | None = None) -> dict:
        scrubbed_text = _redact_log_text(text)
        with self.lock:
            self.last_activity = time.monotonic()
            self.log_seq += 1
            entry = {
                "seq": self.log_seq,
                "ts": time.strftime("%H:%M:%S"),
                "level": level or "info",
                "user": user or "",
                "text": scrubbed_text,
            }
            self.log_entries.append(entry)
            return entry

    def get_logs(
        self,
        since: int = 0,
        user: str | None = None,
        level: str | None = None,
        limit: int = 500,
    ) -> dict:
        with self.lock:
            entries = list(self.log_entries)
            if since > 0:
                entries = [entry for entry in entries if entry["seq"] > since]
            if user:
                wanted_user = user.lstrip("@").lower()
                entries = [entry for entry in entries if entry["user"].lower() == wanted_user]
            if level and level != "all":
                entries = [entry for entry in entries if entry["level"] == level]
            if limit > 0 and len(entries) > limit:
                entries = entries[-limit:]
            return {
                "ok": True,
                "entries": entries,
                "lastSeq": self.log_seq,
                "total": len(self.log_entries),
            }

    def clear_logs(self) -> None:
        with self.lock:
            self.log_entries.clear()
            self.add_log("info", "已清空运行日志")

    def snapshot(self) -> dict:
        with self.lock:
            queue = []
            for item in self.queue:
                queue.append({
                    key: value for key, value in item.items()
                    if not key.startswith("_")
                })
            failures = [dict(failure) for failure in self.failures]
            pending_failures = sum(1 for f in self.failures if f.get("status") in {"failed", "queued"})
            recovered_failures = sum(1 for f in self.failures if f.get("status") == "done")
            elapsed = self.elapsed_base
            if self.started_at and self.running:
                elapsed += int((time.time() - self.started_at) * 1000)
            active = sum(1 for item in self.queue if item.get("status") == "active")
            waiting = sum(1 for item in self.queue if item.get("status") == "waiting")
            paused_disk_count = sum(1 for item in self.queue if item.get("status") == "paused_disk_full")
            snap = {
                "queue": queue,
                "failures": failures,
                "pendingFailureCount": pending_failures,
                "recoveredFailureCount": recovered_failures,
                "settings": dict(self.settings),
                "running": self.running,
                "paused": self.paused,
                "diskPaused": self.disk_paused,
                "diskPauseReason": self.disk_pause_reason,
                "diskPauseAt": self.disk_pause_at,
                "stateSaveError": self._state_save_error,
                "busy": active > 0 or waiting > 0 or paused_disk_count > 0,
                "activeCount": active,
                "pausedDiskCount": paused_disk_count,
                "round": self.round,
                "roundSummary": self.round_summary,
                "elapsedMs": elapsed,
                "logSeq": self.log_seq,
                "cmdHistory": list(self.cmd_history[-50:]),
                "env": self.env_snapshot(),
            }
        snap["workerNodes"] = self.get_worker_nodes_status(live_ping=False)
        central_single = self._load_central_single_queue_items()
        snap["singleTasks"] = central_single
        snap["queue"].extend(central_single)
        return snap

    @staticmethod
    def _parse_single_max_duration(payload: dict) -> int:
        """Parse max_duration / maxDuration or Shortcut durationChoice into seconds."""
        raw_max_dur = payload.get("max_duration")
        if raw_max_dur is None or raw_max_dur == "":
            raw_max_dur = payload.get("maxDuration")
        if raw_max_dur is not None and raw_max_dur != "":
            if isinstance(raw_max_dur, bool):
                return 0
            if isinstance(raw_max_dur, (int, float)):
                return max(0, int(raw_max_dur))
            txt = str(raw_max_dur).strip()
            if txt.isdigit():
                return max(0, int(txt))
            dur_enabled, dur_sec = _parse_shortcut_duration(txt)
            return int(dur_sec) if dur_enabled else 0
        if payload.get("durationChoice") or payload.get("customDuration"):
            dur_enabled, dur_sec = _parse_shortcut_duration(
                payload.get("durationChoice"),
                payload.get("customDuration"),
            )
            return int(dur_sec) if dur_enabled else 0
        return 0

    def _load_central_single_queue_items(self, *, limit: int = 100) -> list[dict]:
        """Load central SQLite single-tweet tasks as negative-ID UI queue projections."""
        try:
            from xdl.config import load_config  # type: ignore
            from xdl.db import QueueStore  # type: ignore
            from xdl.single_tweet import map_task_status_to_ui  # type: ignore

            cfg = load_config()
            if not cfg.queue_db_path.is_file():
                return []
            store = QueueStore(cfg.queue_db_path)
            try:
                rows = store.list_single_tweet_tasks(limit=limit)
            finally:
                store.close()
        except Exception:
            return []

        items: list[dict] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                task_id = int(row["id"])
            except (KeyError, TypeError, ValueError):
                continue
            queue_status = str(row.get("status") or "")
            ui_status, progress_pct = map_task_status_to_ui(queue_status)
            username = str(row.get("username") or "").strip()
            tweet_id = str(row.get("tweet_id") or "").strip()
            target_url = str(row.get("tweet_url") or "").strip() or (
                f"https://x.com/{username}/status/{tweet_id}" if (username and tweet_id) else ""
            )
            file_count = int(row.get("completed_file_count") or 0)
            completed_files = list(row.get("completed_files") or [])
            drive_url = str(row.get("drive_primary_url") or "").strip()
            err_type = str(row.get("last_error_type") or "").strip()
            err_msg = str(row.get("last_error") or "").strip()
            error_text: str | None = None
            if ui_status == "failed" or queue_status == "FAILED_RETRYABLE":
                if err_msg:
                    raw_err = f"[{err_type}] {err_msg}" if err_type else err_msg
                    error_text = _redact_log_text(raw_err)
                else:
                    error_text = err_type or None
            items.append({
                "id": -task_id,
                "queueTaskId": task_id,
                "centralQueue": True,
                "taskKind": "tweet",
                "taskScope": "single",
                "monitored": False,
                "user": username,
                "tweetId": tweet_id,
                "targetUrl": target_url,
                "status": ui_status,
                "queueStatus": queue_status,
                "assignedNode": str(row.get("assigned_node") or ""),
                "progress": int(progress_pct),
                "files": file_count,
                "downloadedTotal": file_count,
                "newFiles": file_count if ui_status == "done" else 0,
                "skippedFiles": 0,
                "driveUrl": drive_url,
                "completedFiles": completed_files,
                "errorType": err_type,
                "error": error_text,
                "retryCount": int(row.get("retry_count") or 0),
                "maxRetries": int(row.get("max_retries") or 0),
                "displayNote": "单条推文",
                "filterSummary": "",
                "lastRunAt": (
                    row.get("stored_at")
                    or row.get("completed_at")
                    or row.get("updated_at")
                    or row.get("created_at")
                    or ""
                ),
                "createdAt": row.get("created_at") or "",
                "recentMedia": [],
            })
        return items

    @staticmethod
    def _parse_node_timestamp(raw: object) -> float | None:
        text = str(raw or "").strip()
        if not text:
            return None
        try:
            val = float(text)
            return val if val > 0 else None
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            return None

    @classmethod
    def _format_node_timestamp(cls, raw: object) -> str:
        ts = cls._parse_node_timestamp(raw)
        if ts is None:
            return ""
        return datetime.fromtimestamp(ts, tz=timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def get_worker_nodes_status(self, *, live_ping: bool = False) -> dict:
        from xdl.config import load_config  # type: ignore

        cfg = load_config()
        cache_key = (str(cfg.queue_db_path), bool(cfg.altare_enabled))
        if not live_ping:
            now_mono = time.monotonic()
            with self._worker_nodes_lock:
                cached_at, cached_key, cached_val = self._worker_nodes_cache
            if cached_val and cached_key == cache_key and (now_mono - cached_at) < 2.0:
                return copy.deepcopy(cached_val)

        if not cfg.queue_db_path.is_file() and not cfg.altare_enabled:
            result = {
                "ok": True,
                "altareEnabled": False,
                "altarePaused": False,
                "syncInProgress": False,
                "disabledAccounts": [],
                "disabledAccountsCount": 0,
                "nodes": {
                    "flexus": {
                        "name": "flexus",
                        "label": "Flexus 主控",
                        "online": True,
                        "status": "online",
                        "lastHeartbeatAt": "",
                        "counts": {"pending": 0, "running": 0, "completed": 0, "failed": 0},
                    },
                    "altare": {
                        "name": "altare",
                        "label": "Altare us-1",
                        "enabled": False,
                        "online": False,
                        "status": "disabled",
                        "dispatchPaused": False,
                        "lastHeartbeatAt": "",
                        "lastError": "",
                        "counts": {"pending": 0, "running": 0, "completed": 0, "failed": 0},
                    },
                },
                "queueTotals": {
                    "total_tasks": 0,
                    "completed_tweets": 0,
                    "accounts": 0,
                    "pending": 0,
                    "running": 0,
                    "completed": 0,
                    "failed": 0,
                    "by_status": {},
                },
            }
            with self._worker_nodes_lock:
                self._worker_nodes_cache = (time.monotonic(), cache_key, copy.deepcopy(result))
            return result

        from xdl.db import QueueStore  # type: ignore

        store = QueueStore(cfg.queue_db_path)
        try:
            if live_ping and cfg.altare_enabled:
                now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
                ping_ok = False
                ping_err = ""
                try:
                    from xdl.box_controller import create_altare_driver  # type: ignore
                except ImportError as exc:
                    ping_err = f"Altare driver unavailable: {exc}"
                else:
                    try:
                        driver = create_altare_driver(cfg)
                        try:
                            ping_res = driver.ping(timeout_sec=5)
                        except TypeError:
                            ping_res = driver.ping()
                        if isinstance(ping_res, dict):
                            ping_ok = bool(ping_res.get("ok"))
                            ping_err = str(ping_res.get("error") or "")
                        else:
                            ping_ok = bool(ping_res)
                            if not ping_ok:
                                ping_err = "SSH ping 失败"
                    except Exception as exc:
                        try:
                            from xdl.redact import redact_text  # type: ignore
                            ping_err = redact_text(str(exc))
                        except Exception:
                            ping_err = str(exc)

                store.set_state("altare_status", "online" if ping_ok else "offline")
                store.set_state("altare_last_ping_at", now_iso)
                if ping_ok:
                    store.set_state("altare_last_heartbeat_at", now_iso)
                    store.set_state("altare_last_error", "")
                else:
                    store.set_state("altare_last_error", ping_err or "SSH ping 失败")

            node_stats = store.get_node_stats(
                altare_enabled=cfg.altare_enabled,
                protected_accounts=cfg.protected_accounts,
                altare_batch_max_bytes=cfg.altare_batch_max_bytes,
            )
            raw_alt_status = str(store.get_state("altare_status", "") or "").strip().lower()
            raw_alt_hb = store.get_state("altare_last_heartbeat_at", "") or ""
            raw_alt_ping = store.get_state("altare_last_ping_at", "") or ""
            raw_alt_err = str(store.get_state("altare_last_error", "") or "")
            raw_alt_paused = str(store.get_state("altare_dispatch_paused", "false") or "false").strip().lower()
            raw_flex_hb = store.get_state("flexus_last_heartbeat_at", "") or ""
            raw_sync_active = str(store.get_state("sync_in_progress", "false") or "false").strip().lower()
            disabled_rows = store.list_disabled_accounts()
        finally:
            store.close()

        sync_in_progress = raw_sync_active in {"1", "true", "yes", "on"}
        disabled_accounts = [
            {
                "username": str(acct.get("username") or ""),
                "consecutiveProbeFailures": int(acct.get("consecutive_probe_failures") or 0),
                "disabledReason": str(acct.get("disabled_reason") or ""),
                "disabledAt": str(acct.get("disabled_at") or ""),
                "lastProbeError": str(acct.get("last_probe_error") or ""),
            }
            for acct in disabled_rows
        ]

        paused_bool = raw_alt_paused in {"1", "true", "yes", "on"}
        flex_hb = self._format_node_timestamp(raw_flex_hb)
        alt_hb_ts = self._parse_node_timestamp(raw_alt_hb)
        alt_ping_ts = self._parse_node_timestamp(raw_alt_ping)
        latest_alt_ts = max((t for t in (alt_hb_ts, alt_ping_ts) if t is not None), default=None)
        ttl_sec = max(180, int(cfg.altare_lease_sec))
        if not cfg.altare_enabled:
            alt_online = False
            alt_status = "disabled"
        else:
            now_ts = time.time()
            alt_online = (
                raw_alt_status == "online"
                and latest_alt_ts is not None
                and (now_ts - latest_alt_ts) <= ttl_sec
            )
            alt_status = "online" if alt_online else "offline"

        alt_hb = self._format_node_timestamp(raw_alt_hb)
        if not alt_hb and alt_online:
            alt_hb = self._format_node_timestamp(raw_alt_ping)

        flex_raw = node_stats.get("flexus") or {}
        alt_raw = node_stats.get("altare") or {}
        result = {
            "ok": True,
            "altareEnabled": bool(cfg.altare_enabled),
            "altarePaused": paused_bool,
            "syncInProgress": sync_in_progress,
            "disabledAccounts": disabled_accounts,
            "disabledAccountsCount": len(disabled_accounts),
            "nodes": {
                "flexus": {
                    "name": "flexus",
                    "label": "Flexus 主控",
                    "online": True,
                    "status": "online",
                    "lastHeartbeatAt": flex_hb,
                    "counts": {
                        "pending": int(flex_raw.get("pending", 0)),
                        "running": int(flex_raw.get("running", 0)),
                        "completed": int(flex_raw.get("completed", 0)),
                        "failed": int(flex_raw.get("failed", 0)),
                    },
                },
                "altare": {
                    "name": "altare",
                    "label": "Altare us-1",
                    "enabled": bool(cfg.altare_enabled),
                    "online": alt_online,
                    "status": alt_status,
                    "dispatchPaused": paused_bool,
                    "lastHeartbeatAt": alt_hb,
                    "lastError": raw_alt_err,
                    "counts": {
                        "pending": int(alt_raw.get("pending", 0)),
                        "running": int(alt_raw.get("running", 0)),
                        "completed": int(alt_raw.get("completed", 0)),
                        "failed": int(alt_raw.get("failed", 0)),
                    },
                },
            },
            "queueTotals": dict(node_stats.get("queue_totals") or {}),
        }
        with self._worker_nodes_lock:
            self._worker_nodes_cache = (time.monotonic(), cache_key, copy.deepcopy(result))
        return result

    def set_altare_dispatch_paused(self, paused: bool) -> dict:
        from xdl.config import load_config  # type: ignore
        from xdl.db import QueueStore  # type: ignore

        cfg = load_config()
        paused_bool = bool(paused)
        store = QueueStore(cfg.queue_db_path)
        try:
            store.set_state("altare_dispatch_paused", "true" if paused_bool else "false")
        finally:
            store.close()
        with self._worker_nodes_lock:
            self._worker_nodes_cache = (0.0, ("", False), {})
        if paused_bool:
            self.add_log("warn", "已暂停 Altare 新任务派单（不影响运行中 batch）")
        else:
            self.add_log("ok", "已恢复 Altare 任务派单")
        return self.get_worker_nodes_status(live_ping=False)

    def reenable_central_account(self, username: str) -> dict:
        from xdl.config import load_config  # type: ignore
        from xdl.db import QueueStore  # type: ignore

        clean_user = str(username or "").strip().lstrip("@").lower()
        if not clean_user:
            return {"ok": False, "error": "请提供有效的用户名"}
        cfg = load_config()
        if not cfg.queue_db_path.is_file():
            return {"ok": False, "error": f"中央队列库不存在: {cfg.queue_db_path}"}
        store = QueueStore(cfg.queue_db_path)
        try:
            acct = store.set_account_enabled(clean_user, True)
        finally:
            store.close()
        if acct is None:
            return {"ok": False, "error": f"未找到监控账号 @{clean_user}"}
        with self._worker_nodes_lock:
            self._worker_nodes_cache = (0.0, ("", False), {})
        self.add_log("ok", f"已手动重新启用监控账号 @{clean_user}", user=clean_user)
        return {
            "ok": True,
            "account": acct,
            "workerNodes": self.get_worker_nodes_status(live_ping=False),
        }

    @staticmethod
    def _existing_probe_path(path: Path) -> Path:
        cur = path
        while not cur.exists():
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
        return cur

    def _get_disk_usage_info(self) -> dict:
        with self.lock:
            settings_copy = dict(self.settings)
        raw_out = Path(settings_copy.get("output") or xdl.DEFAULT_OUTPUT_DIR)
        probe_path = self._existing_probe_path(raw_out)
        try:
            du = shutil.disk_usage(str(probe_path))
            total_bytes = int(getattr(du, "total", 0) or 0)
            used_bytes = int(getattr(du, "used", 0) or 0)
            free_bytes = int(getattr(du, "free", 0) or 0)
            reserve_bytes, resume_bytes = compute_disk_thresholds(total_bytes, settings_copy)
            low_space = free_bytes < reserve_bytes
            can_resume = free_bytes >= resume_bytes
            return {
                "available": True,
                "totalBytes": total_bytes,
                "usedBytes": used_bytes,
                "freeBytes": free_bytes,
                "reserveBytes": int(reserve_bytes),
                "resumeBytes": int(resume_bytes),
                "lowSpace": bool(low_space),
                "canResume": bool(can_resume),
                "outputDir": str(raw_out),
            }
        except OSError:
            reserve_bytes, resume_bytes = compute_disk_thresholds(0, settings_copy)
            return {
                "available": False,
                "totalBytes": 0,
                "usedBytes": 0,
                "freeBytes": 0,
                "reserveBytes": int(reserve_bytes),
                "resumeBytes": int(resume_bytes),
                "lowSpace": False,
                "canResume": False,
                "outputDir": str(raw_out),
            }

    def _scan_local_storage_usage(self, output_root: Path, active_users: set[str], flat: bool) -> dict:
        """Compute local pending-upload bytes and active-download bytes (including .part/.tmp)."""
        now_mono = time.monotonic()
        cached_at, cached_val = self._storage_usage_cache
        if cached_val and (now_mono - cached_at) < 2.0 and cached_val.get("_root") == str(output_root):
            return {k: v for k, v in cached_val.items() if k != "_root"}
        pending_bytes = 0
        pending_files = 0
        active_bytes = 0
        active_files = 0
        part_bytes = 0
        part_files = 0
        active_lower = {u.lower() for u in active_users if u}
        if output_root.is_dir():
            try:
                for path in output_root.rglob("*"):
                    if not path.is_file():
                        continue
                    try:
                        fsize = int(path.stat().st_size)
                    except OSError:
                        continue
                    is_part = path.suffix.lower() in {".part", ".tmp"} or path.name.lower().endswith((".part", ".tmp"))
                    in_active_user = False
                    if active_lower:
                        if flat:
                            in_active_user = any(path.name.lower().startswith(f"{u}_") for u in active_lower)
                        else:
                            try:
                                rel_parts = path.relative_to(output_root).parts
                                in_active_user = bool(rel_parts and rel_parts[0].lower() in active_lower)
                            except ValueError:
                                in_active_user = False
                    if is_part:
                        part_bytes += fsize
                        part_files += 1
                        active_bytes += fsize
                        active_files += 1
                    else:
                        pending_bytes += fsize
                        pending_files += 1
                        if in_active_user:
                            active_bytes += fsize
                            active_files += 1
            except OSError:
                pass
        result = {
            "pendingUploadBytes": pending_bytes,
            "pendingUploadFiles": pending_files,
            "activeDownloadBytes": active_bytes,
            "activeDownloadFiles": active_files,
            "activePartBytes": part_bytes,
            "activePartFiles": part_files,
        }
        self._storage_usage_cache = (now_mono, {**result, "_root": str(output_root)})
        return result

    def _rclone_conf_mtime(self) -> int:
        try:
            return RCLONE_CONFIG_FILE.stat().st_mtime_ns
        except OSError:
            return -1

    def probe_rclone(self, force: bool = False) -> dict:
        conf_mtime = self._rclone_conf_mtime()
        if (
            not force
            and conf_mtime == self._rclone_conf_mtime_ns
            and time.time() - self._rclone_checked < 30
        ):
            return dict(self._rclone_info)
        rclone_bin = shutil.which("rclone")
        remotes: list[str] = []
        configured = False
        if rclone_bin and RCLONE_CONFIG_FILE.is_file():
            try:
                res = subprocess.run(
                    [rclone_bin, "listremotes", "--config", str(RCLONE_CONFIG_FILE)],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    remotes = [
                        line.strip().rstrip(":")
                        for line in (res.stdout or "").splitlines()
                        if line.strip()
                    ]
                    configured = len(remotes) > 0
            except Exception:
                pass
        self._rclone_info = {
            "installed": bool(rclone_bin),
            "configured": configured,
            "remotes": remotes,
        }
        self._rclone_checked = time.time()
        self._rclone_conf_mtime_ns = conf_mtime
        return dict(self._rclone_info)

    def env_snapshot(self) -> dict:
        cookies_source = self.settings.get("cookiesSource", "file")
        cookies_browser = self.settings.get("cookiesBrowser", "chrome")
        cookies = Path(self.settings.get("cookies", ""))
        cookies_found = (
            cookies_browser in xdl.SUPPORTED_BROWSERS
            if cookies_source == "browser"
            else cookies.is_file()
        )
        proxy_mode = self.settings.get("proxyMode", "auto")
        if proxy_mode == "auto":
            if time.time() - self._proxy_checked > 5:
                self._proxy_online = xdl.default_proxy_available()
                self._proxy_checked = time.time()
            proxy_online = self._proxy_online
        else:
            proxy_online = proxy_mode == "manual"
        du_info = self._get_disk_usage_info()
        with self.lock:
            active_users = {
                it["user"] for it in self.queue
                if it.get("status") in {"active", "paused_disk_full"}
            }
            out_dir_path = Path(self.settings.get("output") or xdl.DEFAULT_OUTPUT_DIR)
            flat_layout = self.settings.get("layout") == "flat"
        local_usage = self._scan_local_storage_usage(out_dir_path, active_users, flat_layout)
        with self.lock:
            disk_paused = bool(self.disk_paused)
            disk_pause_reason = self.disk_pause_reason
            disk_pause_at = self.disk_pause_at
            db_health_snap = dict(self.db_health)
        storage_info = {
            **du_info,
            **local_usage,
            "diskPaused": disk_paused,
            "diskPauseReason": disk_pause_reason,
            "diskPauseAt": disk_pause_at,
            "autoResumeCondition": f"剩余空间 ≥ {human_size(du_info['resumeBytes'])}（预留 {human_size(du_info['reserveBytes'])}）",
        }
        rc = self.probe_rclone()
        cloud_target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
        target_remote = cloud_target.split(":", 1)[0]
        remote_meta = self._get_rclone_remote_meta(target_remote)
        tuning = _resolve_cloud_sync_tuning(self.settings.get("cloudSyncProfile"))
        try:
            cloud_stats = xdl.cloud_media_summary()
        except Exception:
            cloud_stats = {"files": 0, "bytes": 0}
        try:
            thumbs_info = xdl.thumbs_summary()
        except Exception:
            thumbs_info = {"count": 0, "bytes": 0, "missing": 0, "ffmpeg": False}
        with self.lock:
            progress_snap = dict(self.cloud_sync_progress)
            progress_snap["activeTransfers"] = [
                dict(t) for t in (self.cloud_sync_progress.get("activeTransfers") or [])
            ]
            progress_snap["recentCompleted"] = [
                dict(t) for t in (self.cloud_sync_progress.get("recentCompleted") or [])
            ]
            failures_snap = [dict(f) for f in self.cloud_sync_failures[:200]]
            failed_count = len(self.cloud_sync_failures)
            pending_users = sorted(self._pending_cloud_users)
            last_sync_snap = dict(self.cloud_last_sync)
            folder_url = self.cloud_folder_url
            user_folders_snap = dict(self.cloud_user_folders)
            quota_snap = dict(self.cloud_quota) if isinstance(self.cloud_quota, dict) else None
            syncing_flag = bool(self.cloud_syncing)
        return {
            "cloudMode": self.cloud_mode,
            "auth": {
                "enabled": self.auth_required,
                "configured": self.auth.is_configured(),
                "username": self.auth.username(),
            },
            "cookiesFound": cookies_found,
            "cookiesSource": cookies_source,
            "cookiesBrowser": cookies_browser,
            "proxyMode": proxy_mode,
            "proxyOnline": proxy_online,
            "galleryDl": self.gdl_version,
            "filterSummary": describe_filter(self.settings),
            "serverUrl": self.server_url,
            "lanUrl": self.lan_url,
            "storage": storage_info,
            "cloudSync": {
                "installed": rc["installed"],
                "configured": rc["configured"],
                "remotes": rc["remotes"],
                "target": cloud_target,
                "targetRemote": target_remote,
                "targetConfigured": target_remote in rc["remotes"],
                "folderUrl": folder_url,
                "userFolders": user_folders_snap,
                "quota": quota_snap,
                "verifiedCount": int(cloud_stats.get("files") or 0),
                "verifiedBytes": int(cloud_stats.get("bytes") or 0),
                "syncing": syncing_flag,
                "lastSync": last_sync_snap,
                "progress": progress_snap,
                "failedCount": failed_count,
                "failures": failures_snap,
                "pendingUsers": pending_users,
                "hasCustomClientId": bool(remote_meta.get("has_custom_client_id")),
                "isDrive": bool(remote_meta.get("is_drive")),
                "profile": tuning,
            },
            "traffic": self.sample_traffic(force=False),
            "thumbs": {
                **thumbs_info,
                "backfilling": self.thumb_backfilling,
            },
            "store": {
                **self.store_summary,
                "ready": self.store_ready,
                "dbHealth": db_health_snap,
            },
        }

    def _probe_gallery_dl(self) -> None:
        try:
            result = subprocess.run(
                [sys.executable, "-m", "gallery_dl", "--version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                self.gdl_version = (result.stdout or result.stderr).strip()
        except Exception:
            self.gdl_version = "未安装"
        self.add_log("info", f"环境检测: gallery-dl {self.gdl_version}")
        self.mark_dirty()

    def _prepare_store(self) -> None:
        try:
            xdl.ensure_download_store()
            health = xdl.check_sqlite_health()
            with self.lock:
                self.db_health = health
            if not health.get("ok", True):
                self.add_log("warn", f"[sqlite] 启动完整性检查异常: {health.get('databases')}")
            result = xdl.backfill_output(self.settings["output"])
            try:
                summary = xdl.media_summary()
            except Exception:
                summary = {
                    "media": self.store_summary.get("media", 0),
                    "tweets": self.store_summary.get("tweets", 0),
                    "bytes": self.store_summary.get("bytes", 0),
                }
            with self.lock:
                self.store_summary = {
                    "media": summary["media"],
                    "tweets": summary["tweets"],
                    "bytes": summary["bytes"],
                    "users": result["users"],
                    "archive": str(xdl.ARCHIVE_FILE),
                }
                self._refresh_item_counts_locked()
                self.store_ready = True
                target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
                output_root = Path(self.settings["output"]).resolve()
                flat_layout = self.settings.get("layout") == "flat"
                need_cloud_reconcile = (
                    summary["media"] == 0
                    or not self.cloud_folder_url
                    or (not flat_layout and not self.cloud_user_folders)
                )
            if result["files"]:
                msg = f"XDL 已标记 {result['files']} 个历史文件（{summary['tweets']} 条推文）"
                print(msg, flush=True)
                self.add_log("info", msg)

            if need_cloud_reconcile:
                rclone_bin = shutil.which("rclone")
                rc = self.probe_rclone(force=True)
                remote_name = target.split(":", 1)[0]
                if rclone_bin and remote_name in rc.get("remotes", []):
                    entries: list[dict] = []
                    updated = 0
                    try:
                        entries, updated = self._reconcile_cloud_index(
                            rclone_bin, target, output_root
                        )
                        summary = xdl.media_summary()
                        with self.lock:
                            self.store_summary = {
                                "media": summary["media"],
                                "tweets": summary["tweets"],
                                "bytes": summary["bytes"],
                                "users": max(self.store_summary.get("users", 0), len(self.cloud_user_folders)),
                                "archive": str(xdl.ARCHIVE_FILE),
                            }
                            self._refresh_item_counts_locked()
                            if self.cloud_last_sync.get("status") == "idle" and entries:
                                self.cloud_last_sync = {
                                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                                    "status": "ok",
                                    "summary": f"已从 {target} 核对 {len(entries)} 个云端媒体",
                                    "files": len(entries),
                                    "updated": updated,
                                    "error": None,
                                }
                        if entries:
                            self.add_log("info", f"[cloud-sync] 启动时已核对 {len(entries)} 个 Google Drive 媒体（同步 {updated} 条档案）")
                    except Exception as exc:
                        self.add_log("warn", f"[cloud-sync] 启动核对云端文件失败: {exc}")

                    try:
                        self._resolve_root_folder_url(rclone_bin, target, force=False)
                    except Exception as exc:
                        self.add_log("warn", f"[cloud-sync] 启动解析云端根目录失败: {exc}")
            self.mark_dirty()
        except Exception:
            traceback.print_exc()

    def _refresh_item_counts_locked(self) -> None:
        for item in self.queue:
            try:
                count = xdl.media_count(item["user"])
                recent = xdl.recent_media(item["user"], 6)
            except Exception:
                continue
            item["downloadedTotal"] = count
            item["files"] = max(int(item.get("files") or 0), count)
            item["recentMedia"] = recent

    def backfill_all(self) -> dict:
        with self.backfill_lock:
            result = xdl.backfill_output(self.settings["output"])
            cloud_entries: list[dict] = []
            with self.lock:
                target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
                output_root = Path(self.settings["output"]).resolve()
            rclone_bin = shutil.which("rclone")
            rc = self.probe_rclone(force=True)
            remote_name = target.split(":", 1)[0]
            if rclone_bin and remote_name in rc.get("remotes", []):
                try:
                    cloud_entries, _ = self._reconcile_cloud_index(rclone_bin, target, output_root)
                except Exception as exc:
                    self.add_log("warn", f"[cloud-sync] 重建档案时核对云端文件失败: {exc}")
                try:
                    self._resolve_root_folder_url(rclone_bin, target, force=False)
                except Exception as exc:
                    self.add_log("warn", f"[cloud-sync] 重建档案时解析根目录失败: {exc}")
            try:
                summary = xdl.media_summary()
            except Exception:
                summary = {
                    "media": self.store_summary.get("media", 0),
                    "tweets": self.store_summary.get("tweets", 0),
                    "bytes": self.store_summary.get("bytes", 0),
                }
            with self.lock:
                self.store_summary = {
                    "media": summary["media"],
                    "tweets": summary["tweets"],
                    "bytes": summary["bytes"],
                    "users": result["users"],
                    "archive": str(xdl.ARCHIVE_FILE),
                }
                self._refresh_item_counts_locked()
                self.store_ready = True
                self.add_log(
                    "info",
                    f"已重建下载档案：{summary['media']} 个媒体 / {summary['tweets']} 条推文"
                    + (f"（含云端 {len(cloud_entries)} 个）" if cloud_entries else ""),
                )
                self.mark_dirty()
        return {
            "files": result["files"],
            "cloudFiles": len(cloud_entries),
            "media": summary["media"],
            "tweets": summary["tweets"],
            "users": result["users"],
        }

    def mark_dirty(self) -> None:
        self.last_activity = time.monotonic()
        self.dirty.set()

    def shutdown(self) -> None:
        self.stop.set()
        with self.lock:
            for item in self.queue:
                if item.get("status") == "active":
                    item["status"] = "paused"
            for process in self.processes.values():
                if process.poll() is None:
                    try:
                        process.terminate()
                    except OSError:
                        pass
        self.save()

    def _saver_loop(self) -> None:
        last_traffic_poll = 0.0
        while not self.stop.is_set():
            woke = self.dirty.wait(5.0)
            if woke:
                self.dirty.clear()
                self.sample_traffic()
                self.save()
                last_traffic_poll = time.monotonic()
            elif time.monotonic() - last_traffic_poll >= 5.0:
                with self.lock:
                    prev_tx = int(self.traffic_state.get("txAccumBytes") or 0)
                    prev_rx = int(self.traffic_state.get("rxAccumBytes") or 0)
                    prev_period = self.traffic_state.get("periodKey")
                self.sample_traffic()
                last_traffic_poll = time.monotonic()
                with self.lock:
                    changed = (
                        int(self.traffic_state.get("txAccumBytes") or 0) != prev_tx
                        or int(self.traffic_state.get("rxAccumBytes") or 0) != prev_rx
                        or self.traffic_state.get("periodKey") != prev_period
                    )
                if changed:
                    self.save()

    def save(self) -> None:
        with self.lock:
            data = {
                "settings": self.settings,
                "queue": [
                    {
                        key: value for key, value in item.items()
                        if not key.startswith("_")
                    }
                    for item in self.queue
                ],
                "failures": self.failures,
                "nextId": self.next_id,
                "nextFailureId": self.next_failure_id,
                "round": self.round,
                "roundSummary": self.round_summary,
                "cmdHistory": self.cmd_history[-50:],
                "cloudLastSync": dict(self.cloud_last_sync),
                "cloudSyncFailures": list(self.cloud_sync_failures[-CLOUD_SYNC_FAILURES_MAX:]),
                "nextCloudFailureId": self.next_cloud_failure_id,
                "cloudFolderUrl": self.cloud_folder_url,
                "cloudFolderTarget": self.cloud_folder_target,
                "cloudUserFolders": dict(self.cloud_user_folders),
                "cloudQuota": dict(self.cloud_quota) if isinstance(self.cloud_quota, dict) else None,
                "traffic": dict(self.traffic_state),
                "diskPaused": self.disk_paused,
                "diskPauseReason": self.disk_pause_reason,
                "diskPauseAt": self.disk_pause_at,
                "diskResumeWasRunning": self._disk_resume_was_running,
            }
        tmp: Path | None = None
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            payload_bytes = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
            tmp = self.state_file.with_name(
                f".{self.state_file.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            with open(tmp, "wb") as handle:
                handle.write(payload_bytes)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            if tmp.stat().st_size != len(payload_bytes):
                raise OSError(errno.ENOSPC, "Incomplete state write")
            os.replace(tmp, self.state_file)
            tmp = None
            with self.lock:
                self._state_save_error = None
        except OSError as exc:
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            now_mono = time.monotonic()
            should_log = False
            with self.lock:
                self._state_save_error = _redact_log_text(str(exc))
                if now_mono - self._last_save_err_log_mono >= 30.0:
                    self._last_save_err_log_mono = now_mono
                    should_log = True
                if is_disk_full_error(exc):
                    self._enter_disk_full_pause_locked(
                        reason=f"状态保存失败（磁盘空间不足）: {exc}",
                        trigger_sync=True,
                        mark_dirty=False,
                    )
            if should_log:
                self.add_log("error", f"保存 gui_state.json 失败（保留原文件未覆盖）: {exc}")

    def _compute_traffic_raw_locked(self) -> int:
        ts = self.traffic_state
        source = ts.get("source") or "app_stream"
        direction = self.settings.get("trafficDirection") or "outbound"
        if source == "proc_net_dev":
            tx_bytes = int(ts.get("txAccumBytes") or 0)
            rx_bytes = int(ts.get("rxAccumBytes") or 0)
            return tx_bytes if direction == "outbound" else (tx_bytes + rx_bytes)
        return int(ts.get("appStreamBytes") or 0)

    def sample_traffic(self, force: bool = False, now: datetime | None = None) -> dict:
        with self.lock:
            quota_gb = float(self.settings.get("trafficQuotaGb") or 1024.0)
            direction = str(self.settings.get("trafficDirection") or "outbound")
            reset_day = int(self.settings.get("trafficResetDay") or 1)
            period_start, next_reset = self._current_traffic_period(reset_day, now=now)
            ts = self.traffic_state
            need_rollover = ts.get("periodKey") != period_start
            due = (
                force
                or need_rollover
                or not ts.get("source")
                or (time.monotonic() - self._traffic_sampled_mono >= 5.0)
            )
            if due:
                proc = self._read_linux_proc_net_dev()
                self._traffic_sampled_mono = time.monotonic()
                if need_rollover:
                    ts["periodKey"] = period_start
                    ts["txAccumBytes"] = 0
                    ts["rxAccumBytes"] = 0
                    ts["offsetBytes"] = 0
                    ts["appStreamBytes"] = 0
                    if proc is not None:
                        cur_rx, cur_tx, ifaces = proc
                        ts["lastProcRx"] = cur_rx
                        ts["lastProcTx"] = cur_tx
                        ts["iface"] = ifaces
                        ts["source"] = "proc_net_dev"
                    else:
                        ts["lastProcRx"] = 0
                        ts["lastProcTx"] = 0
                        ts["iface"] = ""
                        ts["source"] = "app_stream"
                elif proc is not None:
                    cur_rx, cur_tx, ifaces = proc
                    if ts.get("source") != "proc_net_dev":
                        ts["lastProcRx"] = cur_rx
                        ts["lastProcTx"] = cur_tx
                        ts["iface"] = ifaces
                        ts["source"] = "proc_net_dev"
                    else:
                        last_tx = int(ts.get("lastProcTx") or 0)
                        last_rx = int(ts.get("lastProcRx") or 0)
                        delta_tx = (cur_tx - last_tx) if cur_tx >= last_tx else cur_tx
                        delta_rx = (cur_rx - last_rx) if cur_rx >= last_rx else cur_rx
                        ts["txAccumBytes"] = int(ts.get("txAccumBytes") or 0) + max(0, delta_tx)
                        ts["rxAccumBytes"] = int(ts.get("rxAccumBytes") or 0) + max(0, delta_rx)
                        ts["lastProcTx"] = cur_tx
                        ts["lastProcRx"] = cur_rx
                        ts["iface"] = ifaces
                elif not ts.get("source"):
                    ts["source"] = "app_stream"
                ts["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")

            source = ts.get("source") or "app_stream"
            tx_bytes = int(ts.get("txAccumBytes") or 0)
            rx_bytes = int(ts.get("rxAccumBytes") or 0)
            app_stream_bytes = int(ts.get("appStreamBytes") or 0)
            offset_bytes = int(ts.get("offsetBytes") or 0)
            raw = self._compute_traffic_raw_locked()
            used_bytes = max(0, raw + offset_bytes)
            quota_bytes = int(round(quota_gb * (1024 ** 3)))
            percent = (
                round(min(999.9, used_bytes * 100.0 / quota_bytes), 1)
                if quota_bytes > 0
                else 0.0
            )
            return {
                "usedBytes": used_bytes,
                "quotaBytes": quota_bytes,
                "quotaGb": quota_gb,
                "percent": percent,
                "direction": direction,
                "resetDay": reset_day,
                "periodStart": period_start,
                "nextReset": next_reset,
                "source": source,
                "iface": ts.get("iface") or "",
                "txBytes": tx_bytes,
                "rxBytes": rx_bytes,
                "appStreamBytes": app_stream_bytes,
                "offsetBytes": offset_bytes,
                "updatedAt": ts.get("updatedAt") or "",
            }

    def record_stream_bytes(self, nbytes: int) -> None:
        if not nbytes or int(nbytes) <= 0:
            return
        with self.lock:
            self.traffic_state["appStreamBytes"] = int(self.traffic_state.get("appStreamBytes") or 0) + int(nbytes)
            self.traffic_state["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self.mark_dirty()

    def configure_traffic(self, payload: dict) -> dict:
        with self.lock:
            if "quotaGb" in payload and payload["quotaGb"] not in {None, ""}:
                self.settings["trafficQuotaGb"] = payload["quotaGb"]
            if "direction" in payload and payload["direction"] not in {None, ""}:
                self.settings["trafficDirection"] = payload["direction"]
            if "resetDay" in payload and payload["resetDay"] not in {None, ""}:
                self.settings["trafficResetDay"] = payload["resetDay"]
            self._sanitize_settings_locked()

            if payload.get("resetCycle"):
                ts = self.traffic_state
                ts["txAccumBytes"] = 0
                ts["rxAccumBytes"] = 0
                ts["offsetBytes"] = 0
                ts["appStreamBytes"] = 0
                proc = self._read_linux_proc_net_dev()
                if proc is not None:
                    ts["lastProcRx"], ts["lastProcTx"], ts["iface"] = proc
                    ts["source"] = "proc_net_dev"
                else:
                    ts["lastProcRx"] = 0
                    ts["lastProcTx"] = 0
                    ts["iface"] = ""
                    ts["source"] = "app_stream"
                self._traffic_sampled_mono = time.monotonic()

            traffic = self.sample_traffic(force=True)
            cal_raw = payload.get("calibratedUsedGb")
            if cal_raw is not None and str(cal_raw).strip() != "":
                cal_gb = float(cal_raw)
                if cal_gb != cal_gb or cal_gb < 0:
                    raise ValueError("已用流量校准值不能为负数")
                raw = self._compute_traffic_raw_locked()
                self.traffic_state["offsetBytes"] = int(round(cal_gb * (1024 ** 3))) - raw
                traffic = self.sample_traffic(force=False)
            self.mark_dirty()
            return traffic

    # ---------- queue ----------

    def _mirror_to_distributed_queue(
        self,
        username: str,
        tweet_id: str | None = None,
        tweet_url: str | None = None,
    ) -> bool:
        """Mirror GUI/Shortcut enqueue operations to the distributed SQLite queue when enabled."""
        if os.environ.get("XDL_QUEUE_BRIDGE", "").strip().lower() not in {"1", "true", "yes"}:
            return False
        clean_user = str(username or "").strip().lstrip("@")
        if not clean_user or not USER_RE.fullmatch(clean_user):
            return False
        try:
            from xdl.config import load_config  # type: ignore
            from xdl.db import QueueStore  # type: ignore
        except Exception:
            return False

        store = None
        try:
            cfg = load_config()
            store = QueueStore(cfg.queue_db_path)

            def _call_compatible(fn, candidate_kwargs: dict):
                sig = inspect.signature(fn)
                params = sig.parameters
                if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    return fn(**candidate_kwargs)
                return fn(**{k: v for k, v in candidate_kwargs.items() if k in params})

            upsert_params = inspect.signature(store.upsert_account).parameters
            if "username" in upsert_params:
                _call_compatible(store.upsert_account, {"username": clean_user})
            else:
                store.upsert_account(clean_user)

            if tweet_id:
                clean_tid = str(tweet_id).strip()
                clean_url = str(tweet_url or "").strip() or f"https://x.com/{clean_user}/status/{clean_tid}"
                _call_compatible(
                    store.enqueue_tweet_task,
                    {
                        "username": clean_user,
                        "tweet_id": clean_tid,
                        "tweet_url": clean_url,
                        "url": clean_url,
                        "source": "shortcut",
                    },
                )
            return True
        except Exception as exc:
            self.add_log("warn", f"[queue-bridge] 同步分布式队列失败: {exc}", user=clean_user)
            return False
        finally:
            if store is not None and hasattr(store, "close"):
                try:
                    store.close()
                except Exception:
                    pass

    def add_users(self, users: list[str]) -> dict:
        added = 0
        skipped = 0
        added_users: list[str] = []
        with self.lock:
            existing = {
                item["user"].lower()
                for item in self.queue
                if item.get("taskKind", "account") != "tweet"
            }
            for user in users:
                user = str(user).strip().lstrip("@")
                if not USER_RE.fullmatch(user):
                    continue
                if user.lower() in existing:
                    skipped += 1
                    continue
                item = {
                    "id": self.next_id,
                    "taskKind": "account",
                    "user": user,
                    "status": "waiting",
                    "progress": 0,
                    "files": 0,
                    "error": None,
                    "failedCount": 0,
                    "retried": False,
                    "retryOnly": False,
                    "newFiles": 0,
                    "skippedFiles": 0,
                    "downloadedTotal": 0,
                    "filterSummary": describe_filter(self.settings),
                }
                try:
                    known = xdl.media_count(user)
                    item["files"] = known
                    item["downloadedTotal"] = known
                    item["recentMedia"] = xdl.recent_media(user, 6)
                except Exception:
                    item["recentMedia"] = []
                self.queue.append(item)
                self.next_id += 1
                existing.add(user.lower())
                added_users.append(user)
                added += 1
            if added:
                self.add_log("info", f"已加入 {added} 个账号到下载队列")
            self.mark_dirty()
        for uname in added_users:
            self._mirror_to_distributed_queue(uname)
        return {"added": added, "skipped": skipped}

    def remove_items(self, ids: list[int]) -> None:
        wanted = {int(value) for value in ids}
        with self.lock:
            for item_id in wanted:
                item = self._find_item(item_id)
                if item is not None:
                    item["_stopped"] = True
                process = self.processes.pop(item_id, None)
                if process and process.poll() is None:
                    try:
                        process.terminate()
                    except OSError:
                        pass
            self.queue = [item for item in self.queue if item["id"] not in wanted]
            self.failures = [
                failure for failure in self.failures
                if failure.get("ownerId") not in wanted
            ]
            self.mark_dirty()

    def clear_done(self) -> None:
        with self.lock:
            keep = [
                item for item in self.queue
                if item.get("status") != "done"
            ]
            removed = {item["id"] for item in self.queue} - {item["id"] for item in keep}
            self.queue = keep
            self.failures = [
                failure for failure in self.failures
                if failure.get("ownerId") not in removed
            ]
            self.mark_dirty()

    def reorder(self, ids: list[int]) -> None:
        wanted = [int(value) for value in ids]
        with self.lock:
            order = {item_id: index for index, item_id in enumerate(wanted)}
            self.queue.sort(key=lambda item: order.get(item["id"], len(order)))
            self.mark_dirty()

    # ---------- settings ----------

    def update_settings(self, payload: dict) -> dict:
        with self.lock:
            old_target = self.settings.get("cloudSyncTarget")
            for key in self.settings:
                if key in payload:
                    self.settings[key] = payload[key]
            self._sanitize_settings_locked()
            if self.settings.get("cloudSyncTarget") != old_target:
                self.cloud_folder_url = ""
                self.cloud_folder_target = ""
                self.cloud_user_folders.clear()
                self.cloud_quota = None
            self.mark_dirty()
            return dict(self.settings)

    # ---------- command bar ----------

    def execute_command(self, raw_cmd: str) -> dict:
        cmd_text = str(raw_cmd or "").strip()
        if not cmd_text:
            return {"ok": False, "error": "请输入命令"}

        with self.lock:
            if not self.cmd_history or self.cmd_history[-1] != cmd_text:
                self.cmd_history.append(cmd_text)
                if len(self.cmd_history) > 50:
                    self.cmd_history = self.cmd_history[-50:]
            self.add_log("cmd", f"$ {cmd_text}")
            self.mark_dirty()

        try:
            tokens = [_strip_quotes(t) for t in shlex.split(cmd_text, posix=False)]
        except ValueError as exc:
            err = f"命令语法错误: {exc}"
            self.add_log("error", err)
            return {"ok": False, "error": err}

        if tokens and tokens[0].lower() in {"xdl", "xdl.cmd", "xdl.exe", "x_downloader.py"}:
            tokens = tokens[1:]

        if not tokens:
            msg = "提示: 输入用户名（如 elonmusk --videos-only --max-duration 60）或 --help 查看参数"
            self.add_log("info", msg)
            return {"ok": True, "action": "help", "message": msg, "state": self.snapshot()}

        first = tokens[0].lower()
        if first in {"-h", "--help", "help"}:
            help_lines = [
                "XDL 命令用法:",
                "  xdl <用户名或主页URL...> [选项]   加入队列并开始下载",
                "  常用选项:",
                "    --videos-only / --images-only / --media-type <all|videos|images>",
                "    --max-duration <60|1m|01:30|0>   限制单条视频最长时长（0 为不限）",
                "    --limit <N>                      限制每个账号最近 N 条推文",
                "    --media-only / --no-media-only   仅抓取 /media 页面或全量推文",
                "    --full / --incremental           全量扫描 / 增量跳过已下载",
                "    --stop-after-skips <N>           连续跳过 N 条后停止本轮",
                "    --proxy <URL> / --no-proxy       指定代理或强制直连",
                "    -o <目录>  -c <cookies.txt>  --cookies-from-browser <chrome|edge|...>",
                "    --queue-only                     仅加入队列与更新参数，不立即开始",
                "  管理命令: --retry [用户名] | --status | --clear-queue",
            ]
            for line in help_lines:
                self.add_log("info", line)
            return {"ok": True, "action": "help", "message": "已在实时日志输出命令帮助", "state": self.snapshot()}

        if first in {"--status", "--queue", "status"}:
            snap = self.snapshot()
            pending_fail = sum(1 for f in snap["failures"] if f.get("status") in {"failed", "queued"})
            filt = describe_filter(self.settings) or "不限"
            summary = (
                f"当前状态: 队列 {len(snap['queue'])} 个账号 · 失败 {pending_fail} 条 · "
                f"轮次 第 {snap['round']} 轮 · 筛选 {filt}"
            )
            self.add_log("info", summary)
            return {"ok": True, "action": "status", "message": summary, "state": snap}

        if first == "--clear-queue":
            with self.lock:
                self.failures = [
                    f for f in self.failures if f.get("status") not in {"failed", "queued"}
                ]
                for item in self.queue:
                    item["failedCount"] = len(self._pending_for(item["id"]))
                self.mark_dirty()
            xdl.clear_retry_queue()
            self.add_log("ok", "已清空失败队列")
            return {"ok": True, "action": "clear", "message": "已清空失败队列", "state": self.snapshot()}

        if first == "--retry":
            target_user = tokens[1].lstrip("@") if len(tokens) > 1 and not tokens[1].startswith("-") else None
            if target_user:
                res = self.retry_account(target_user)
                if not res.get("ok") and not res.get("queued"):
                    err = res.get("error") or f"@{target_user} 没有可重试项"
                    self.add_log("warn", err)
                    return {"ok": False, "error": err}
                msg = f"已重新排队重试 @{target_user}"
                self.add_log("info", msg)
                return {"ok": True, "action": "retry", "message": msg, "state": self.snapshot()}
            with self.lock:
                retry_ids = [
                    f["id"] for f in self.failures
                    if is_failure_retryable(f, self.settings["maxRetries"])
                ]
            if not retry_ids:
                msg = "失败队列中没有可重试的项目"
                self.add_log("warn", msg)
                return {"ok": True, "action": "retry", "message": msg, "state": self.snapshot()}
            res = self.retry_failures(retry_ids)
            if res.get("diskFull") and not res.get("queued"):
                err = res.get("error") or "磁盘空间不足，已暂停重试并触发云盘同步"
                self.add_log("warn", err)
                return {"ok": False, "error": err, "diskFull": True, "state": self.snapshot()}
            msg = f"已加入 {res.get('queued', 0)} 个失败项重试"
            self.add_log("info", msg)
            return {"ok": True, "action": "retry", "message": msg, "state": self.snapshot()}

        # Parse targets and inline flags
        patch: dict = {}
        targets: list[str] = []
        queue_only = False
        idx = 0
        try:
            while idx < len(tokens):
                tok = tokens[idx]
                if tok.startswith("-") and tok != "-":
                    if "=" in tok:
                        flag, inline_val = tok.split("=", 1)
                        has_inline = True
                    else:
                        flag, inline_val = tok, None
                        has_inline = False
                    low = flag.lower()

                    def next_val() -> str:
                        nonlocal idx
                        if has_inline:
                            return inline_val or ""
                        if idx + 1 >= len(tokens):
                            raise ValueError(f"参数 {flag} 缺少值")
                        idx += 1
                        return tokens[idx]

                    if low in {"-o", "--output"}:
                        if self.cloud_mode:
                            raise ValueError("云端模式已锁定服务器下载目录，禁止修改 -o/--output")
                        patch["output"] = next_val()
                    elif low in {"-c", "--cookies"}:
                        if self.cloud_mode:
                            raise ValueError("云端模式已锁定 Cookie 路径，请在界面中上传或填写 Cookie")
                        patch["cookiesSource"] = "file"
                        patch["cookies"] = next_val()
                    elif low == "--cookies-from-browser":
                        if self.cloud_mode:
                            raise ValueError("云端模式不支持读取客户端浏览器 Cookie，请使用界面导入功能")
                        browser = next_val().lower()
                        if browser not in xdl.SUPPORTED_BROWSERS:
                            raise ValueError(f"不支持的浏览器: {browser}")
                        patch["cookiesSource"] = "browser"
                        patch["cookiesBrowser"] = browser
                    elif low == "--media-only":
                        patch["mediaOnly"] = True
                    elif low == "--no-media-only":
                        patch["mediaOnly"] = False
                    elif low == "--limit":
                        patch["limit"] = max(0, int(next_val()))
                    elif low == "--full":
                        patch["incremental"] = False
                    elif low == "--incremental":
                        patch["incremental"] = True
                    elif low == "--stop-after-skips":
                        patch["stopAfterSkips"] = max(0, int(next_val()))
                    elif low == "--proxy":
                        patch["proxyMode"] = "manual"
                        patch["proxyAddr"] = next_val()
                    elif low == "--no-proxy":
                        patch["proxyMode"] = "off"
                    elif low == "--max-duration":
                        secs = xdl.parse_duration_seconds(next_val())
                        if secs <= 0:
                            patch["durationFilterEnabled"] = False
                        else:
                            patch["durationFilterEnabled"] = True
                            patch["maxVideoDuration"] = max(5, min(7200, secs))
                    elif low == "--media-type":
                        val = next_val().lower()
                        if val not in {"all", "videos", "images", "video", "image", "photo", "photos"}:
                            raise ValueError(f"无效的 --media-type: {val}（可选 all / videos / images）")
                        patch["mediaType"] = xdl.normalize_media_type(val)
                    elif low == "--videos-only":
                        patch["mediaType"] = "videos"
                    elif low == "--images-only":
                        patch["mediaType"] = "images"
                    elif low == "--queue-only":
                        queue_only = True
                    elif low == "--flat":
                        patch["layout"] = "flat"
                    elif low == "--per-user":
                        patch["layout"] = "per-user"
                    else:
                        raise ValueError(f"未知参数: {flag}")
                else:
                    user = _extract_cmd_user(tok)
                    if not user:
                        raise ValueError(f"无效的用户名或链接: {tok}")
                    if user.lower() not in {u.lower() for u in targets}:
                        targets.append(user)
                idx += 1
        except ValueError as exc:
            err = str(exc)
            self.add_log("error", err)
            return {"ok": False, "error": err}

        if patch:
            self.update_settings(patch)

        if not targets:
            if not patch:
                err = "请指定要下载的博主用户名或链接"
                self.add_log("warn", err)
                return {"ok": False, "error": err}
            filt = describe_filter(self.settings) or "全部媒体"
            msg = f"已更新运行配置（当前筛选：{filt}）"
            self.add_log("info", msg)
            return {"ok": True, "action": "settings", "message": msg, "state": self.snapshot()}

        self.add_users(targets)
        filt_label = describe_filter(self.settings)
        with self.lock:
            wanted = {u.lower() for u in targets}
            for item in self.queue:
                if item.get("taskKind", "account") != "tweet" and item["user"].lower() in wanted:
                    item.pop("settingsOverride", None)
                    item["filterSummary"] = filt_label
                    if item.get("status") in {"done", "failed", "paused", "paused_disk_full"}:
                        item["status"] = "waiting"
                        item["progress"] = 0
                        item["error"] = None
                        item["newFiles"] = 0
                        item["skippedFiles"] = 0
            self.mark_dirty()

        if not queue_only:
            self.start()
            msg = f"已启动下载: {', '.join('@' + u for u in targets)}" + (f"（{filt_label}）" if filt_label else "")
        else:
            msg = f"已加入队列: {', '.join('@' + u for u in targets)}" + (f"（{filt_label}）" if filt_label else "")
        self.add_log("info", msg)
        return {"ok": True, "action": "run", "users": targets, "message": msg, "state": self.snapshot()}

    # ---------- scheduling ----------

    def _effective_item_settings_locked(self, item: dict) -> dict:
        settings = dict(self.settings)
        override = item.get("settingsOverride")
        if isinstance(override, dict) and override:
            settings.update(override)
        return settings

    def start(self, *, requeue_done: bool = True, resume_paused: bool = True) -> None:
        info = self._get_disk_usage_info()
        with self.lock:
            if self.disk_paused or info.get("lowSpace"):
                if info.get("lowSpace"):
                    self._enter_disk_full_pause_locked(
                        reason=f"磁盘剩余 {human_size(info['freeBytes'])} 低于安全预留 {human_size(info['reserveBytes'])}",
                        free_bytes=info["freeBytes"],
                        reserve_bytes=info["reserveBytes"],
                        trigger_sync=True,
                    )
                    self._disk_resume_was_running = True
                    return
                health = xdl.check_sqlite_health()
                self.db_health = health
                if not health.get("ok", True):
                    self.disk_pause_reason = "SQLite 数据库完整性异常，请检查后恢复"
                    self.add_log("error", f"无法恢复下载：{self.disk_pause_reason}")
                    self.mark_dirty()
                    return
                self.disk_paused = False
                self.disk_pause_reason = ""
                self.disk_pause_at = None
                self._disk_resume_was_running = False
            filt_label = describe_filter(self.settings)
            for item in self.queue:
                if resume_paused and item.get("status") in {"paused", "paused_disk_full"}:
                    item["status"] = "waiting"
                    if item.get("error"):
                        item["error"] = None
                    item["filterSummary"] = describe_filter(self._effective_item_settings_locked(item))
                elif requeue_done and item.get("status") == "done":
                    item.pop("settingsOverride", None)
                    item["status"] = "waiting"
                    item["progress"] = 0
                    item["error"] = None
                    item["newFiles"] = 0
                    item["skippedFiles"] = 0
                    item["filterSummary"] = filt_label
            if not requeue_done and self.running and not self.paused:
                self.mark_dirty()
                return
            if self.round_summary is not None:
                self.round += 1
                self.round_stats = {"ok": 0, "failed": 0, "files": 0, "skipped": 0}
                self.round_summary = None
            self.running = True
            self.paused = False
            if self.started_at is None:
                self.started_at = time.time()
            self.add_log(
                "info",
                f"第 {self.round} 轮开始下载" + (f"（筛选：{filt_label}）" if filt_label else ""),
            )
            self.mark_dirty()

    def pause(self) -> None:
        with self.lock:
            self.paused = True
            self._disk_resume_was_running = False
            if self.started_at:
                self.elapsed_base += int((time.time() - self.started_at) * 1000)
                self.started_at = None
            self.add_log("warn", "已暂停调度：当前活跃账号完成后不再启动新任务")
            if self.settings.get("cloudSyncEnabled") and self._pending_cloud_users:
                self._dispatch_pending_cloud_sync_locked()
            self.mark_dirty()

    def stop_all(self) -> dict:
        with self.lock:
            self.running = False
            self.paused = False
            self.disk_paused = False
            self.disk_pause_reason = ""
            self.disk_pause_at = None
            self._disk_resume_was_running = False
            if self.started_at:
                self.elapsed_base += int((time.time() - self.started_at) * 1000)
                self.started_at = None
            for item in self.queue:
                if item.get("status") in {"active", "waiting", "paused_disk_full"}:
                    item["_stopped"] = True
                    item.pop("_diskPaused", None)
                    item["status"] = "paused"
                    item["error"] = None
            for process in list(self.processes.values()):
                if process.poll() is None:
                    try:
                        process.terminate()
                    except OSError:
                        pass
            self.add_log("warn", "已停止所有进行中的下载任务")
            if self.settings.get("cloudSyncEnabled") and self._pending_cloud_users:
                self._dispatch_pending_cloud_sync_locked()
            self.mark_dirty()
            return {"ok": True}

    def _enter_disk_full_pause_locked(
        self,
        reason: str,
        *,
        free_bytes: int | None = None,
        reserve_bytes: int | None = None,
        trigger_sync: bool = True,
        mark_dirty: bool = True,
    ) -> None:
        was_paused = self.disk_paused
        clean_reason = _redact_log_text(reason or "磁盘可用空间低于安全预留")
        self.disk_paused = True
        self.disk_pause_reason = clean_reason
        if not self.disk_pause_at:
            self.disk_pause_at = time.strftime("%Y-%m-%d %H:%M:%S")
        if self.running or any(
            it.get("status") in {"active", "waiting", "paused_disk_full"}
            for it in self.queue
        ):
            self._disk_resume_was_running = True
        if self.started_at:
            self.elapsed_base += int((time.time() - self.started_at) * 1000)
            self.started_at = None
        for item in self.queue:
            if item.get("status") == "active":
                item["_diskPaused"] = True
                item["status"] = "paused_disk_full"
                item["resumeFullScan"] = True
                item["error"] = clean_reason
                active_fids = list(item.pop("_activeRetryFailureIds", []))
                if active_fids:
                    existing_rids = list(item.get("_retryFailureIds") or [])
                    for fid in active_fids:
                        if fid not in existing_rids:
                            existing_rids.append(fid)
                    item["_retryFailureIds"] = existing_rids
                    for f in self.failures:
                        if f.get("id") in active_fids and f.get("status") == "queued":
                            f["status"] = "failed"
                proc = self.processes.get(item["id"])
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                    except OSError:
                        pass
        if not was_paused:
            space_note = (
                f"（剩余 {human_size(free_bytes)} / 预留 {human_size(reserve_bytes)}）"
                if free_bytes is not None and reserve_bytes is not None
                else ""
            )
            self.add_log(
                "warn",
                f"[disk-guard] 触发磁盘背压暂停{space_note}：{clean_reason}（已保留 .part 断点，不消耗重试次数）",
            )
        if trigger_sync and self.settings.get("cloudSyncEnabled"):
            self._trigger_disk_pressure_sync_locked(force=True)
        if mark_dirty:
            self.mark_dirty()

    def _handle_disk_full_during_item(
        self,
        item_id: int,
        user: str,
        error_msg: str,
        *,
        record_failure: bool = True,
    ) -> None:
        clean_err = _redact_log_text(error_msg)
        with self.lock:
            item = self._find_item(item_id)
            if item is not None:
                if record_failure:
                    self._add_failure_locked(
                        item,
                        {
                            "name": f"@{user} 账号级失败",
                            "reason": "disk_full",
                            "note": clean_err,
                            "tweetId": None,
                            "size": "—",
                        },
                    )
                    item["failedCount"] = len(self._pending_for(item["id"]))
                item["_diskPaused"] = True
                item["status"] = "paused_disk_full"
                item["resumeFullScan"] = True
                item["error"] = clean_err
            self._enter_disk_full_pause_locked(reason=clean_err, trigger_sync=True)

    def _maybe_resume_from_disk_pause_locked(self, info: dict) -> bool:
        if not self.disk_paused:
            return True
        if not info.get("available") or not info.get("canResume"):
            return False
        health = xdl.check_sqlite_health()
        self.db_health = health
        if not health.get("ok", True):
            self.disk_pause_reason = "SQLite WAL/完整性校验未通过，暂不自动恢复"
            self.mark_dirty()
            return False
        resumed_items = 0
        for item in self.queue:
            if item.get("status") == "paused_disk_full":
                item["status"] = "waiting"
                item["error"] = None
                item.pop("_diskPaused", None)
                resumed_items += 1
        self.disk_paused = False
        self.disk_pause_reason = ""
        self.disk_pause_at = None
        if self._disk_resume_was_running or resumed_items > 0:
            self.running = True
            self.paused = False
            if self.started_at is None:
                self.started_at = time.time()
        self._disk_resume_was_running = False
        self.add_log(
            "ok",
            f"[disk-guard] 磁盘空间已恢复（剩余 {human_size(info['freeBytes'])} ≥ 恢复阈值 {human_size(info['resumeBytes'])}），自动恢复 {resumed_items} 个任务",
        )
        self.mark_dirty()
        return True

    def _check_disk_backpressure(self, *, force: bool = False) -> bool:
        """Check free disk space, pause downloads on low space, dispatch stage-sync, and auto-resume when freed."""
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_disk_check_mono) < DISK_MONITOR_INTERVAL_SEC:
            return self.disk_paused
        self._last_disk_check_mono = now_mono
        info = self._get_disk_usage_info()
        with self.lock:
            if self.disk_paused:
                if info.get("available") and info.get("canResume"):
                    if self._maybe_resume_from_disk_pause_locked(info):
                        return False
                elif self.settings.get("cloudSyncEnabled"):
                    self._trigger_disk_pressure_sync_locked(force=False)
                return True

            has_work = self.running or any(
                it.get("status") in {"active", "waiting"} for it in self.queue
            )
            if not has_work:
                return False
            if info.get("lowSpace"):
                self._enter_disk_full_pause_locked(
                    reason=f"磁盘剩余 {human_size(info['freeBytes'])} 低于安全预留 {human_size(info['reserveBytes'])}",
                    free_bytes=info["freeBytes"],
                    reserve_bytes=info["reserveBytes"],
                    trigger_sync=True,
                )
                return True

            if (
                self.settings.get("cloudSyncEnabled")
                and self.settings.get("cloudSyncDeleteLocal", True)
                and not self.cloud_syncing
                and not self._cloud_dispatch_active
                and not self._stage_sync_dispatch_active
                and (now_mono - self._last_stage_sync_mono) >= 10.0
            ):
                output_root = Path(self.settings["output"]).resolve()
                flat = self.settings.get("layout") == "flat"
                stageable = self.collect_stageable_files(output_root, flat=flat)
                if stageable:
                    stage_bytes = sum(rec["size"] for rec in stageable)
                    tight_headroom = (
                        bool(info.get("available"))
                        and info.get("freeBytes", 0) < (info.get("reserveBytes", 0) + STAGE_SYNC_WARNING_HEADROOM_BYTES)
                    )
                    if (
                        tight_headroom
                        or stage_bytes >= STAGE_SYNC_BYTES_THRESHOLD
                        or len(stageable) >= STAGE_SYNC_FILES_THRESHOLD
                    ):
                        self._last_stage_sync_mono = now_mono
                        self._dispatch_stage_sync_locked()
            return False

    def resume_from_disk_pause(self) -> dict:
        """Manually verify disk space & SQLite health to resume from disk pause, or trigger sync if still low."""
        info = self._get_disk_usage_info()
        with self.lock:
            if not self.disk_paused:
                return {"ok": True, "resumed": True, "diskPaused": False}
            if info.get("available") and info.get("freeBytes", 0) < info.get("reserveBytes", 0):
                if self.settings.get("cloudSyncEnabled"):
                    self._trigger_disk_pressure_sync_locked(force=True)
                return {
                    "ok": False,
                    "resumed": False,
                    "diskPaused": True,
                    "error": f"磁盘剩余 {human_size(info['freeBytes'])} 仍低于安全预留 {human_size(info['reserveBytes'])}，已触发云盘同步释放空间",
                }
            health = xdl.check_sqlite_health()
            self.db_health = health
            if not health.get("ok", True):
                return {
                    "ok": False,
                    "resumed": False,
                    "diskPaused": True,
                    "error": "SQLite 完整性校验未通过，暂无法恢复",
                }
            resumed_items = 0
            for item in self.queue:
                if item.get("status") == "paused_disk_full":
                    item["status"] = "waiting"
                    item["error"] = None
                    item.pop("_diskPaused", None)
                    resumed_items += 1
            self.disk_paused = False
            self.disk_pause_reason = ""
            self.disk_pause_at = None
            if self._disk_resume_was_running or resumed_items > 0:
                self.running = True
                self.paused = False
                if self.started_at is None:
                    self.started_at = time.time()
            self._disk_resume_was_running = False
            self.add_log("ok", f"[disk-guard] 手动恢复下载队列（恢复 {resumed_items} 个任务）")
            self.mark_dirty()
            return {"ok": True, "resumed": True, "diskPaused": False, "resumedItems": resumed_items}

    def _scheduler_loop(self) -> None:
        while not self.stop.is_set():
            try:
                self._scheduler_tick()
            except Exception:
                traceback.print_exc()
            time.sleep(0.4)

    def _scheduler_tick(self) -> None:
        disk_blocked = self._check_disk_backpressure()
        with self.lock:
            if disk_blocked or self.disk_paused:
                return
            if not self.running or self.paused:
                return
            active = sum(1 for item in self.queue if item.get("status") == "active")
            waiting = [item for item in self.queue if item.get("status") == "waiting"]
            if waiting and active < self.settings["concurrency"]:
                room = self.settings["concurrency"] - active
                for item in waiting[:room]:
                    self._launch(item)
            active = sum(1 for item in self.queue if item.get("status") == "active")
            waiting = [item for item in self.queue if item.get("status") == "waiting"]
            if active == 0 and not waiting and not self.disk_paused:
                self._finish_round()

    def _launch(self, item: dict) -> None:
        info = self._get_disk_usage_info()
        if self.disk_paused or info.get("lowSpace"):
            self._enter_disk_full_pause_locked(
                reason=f"磁盘剩余 {human_size(info['freeBytes'])} 低于安全预留 {human_size(info['reserveBytes'])}",
                free_bytes=info["freeBytes"],
                reserve_bytes=info["reserveBytes"],
                trigger_sync=True,
            )
            return
        item["status"] = "active"
        item["progress"] = 2
        item["error"] = None
        item["_startedAt"] = time.time()
        item["_stageSyncedCount"] = 0
        item.pop("_stopped", None)
        item.pop("_diskPaused", None)
        failure_ids = list(item.pop("_retryFailureIds", []))
        item["_activeRetryFailureIds"] = list(failure_ids)
        item["retryOnly"] = bool(failure_ids)
        for failure in self.failures:
            if failure["id"] in failure_ids:
                failure["status"] = "queued"
        settings = self._effective_item_settings_locked(item)
        item["filterSummary"] = describe_filter(settings)
        user = item["user"]
        item_id = item["id"]
        task_kind = item.get("taskKind") or "account"
        task_label = "单条推文任务" if task_kind == "tweet" else "任务"
        self.add_log(
            "info",
            f"开始{task_label} @{user}" + (f"（{item['filterSummary']}）" if item["filterSummary"] else ""),
            user=user,
        )
        self.mark_dirty()
        threading.Thread(
            target=self._run_item_safe,
            args=(item_id, user, failure_ids, settings),
            daemon=True,
        ).start()

    def _run_item_safe(
        self,
        item_id: int,
        user: str,
        failure_ids: list[int],
        settings: dict,
    ) -> None:
        try:
            self._run_item(item_id, user, failure_ids, settings)
        except Exception as exc:
            traceback.print_exc()
            if is_disk_full_error(exc):
                err_note = _redact_log_text(f"内部错误: {exc}")
                self.add_log("warn", f"@{user} 遭遇磁盘空间/SQLite 写满，已暂停等待释放: {err_note}", user=user)
                self._handle_disk_full_during_item(item_id, user, err_note, record_failure=True)
                with self.lock:
                    item = self._find_item(item_id)
                    if item is not None:
                        item.pop("_retryFailureIds", None)
                    self.processes.pop(item_id, None)
                    self.mark_dirty()
                return
            self.add_log("error", f"@{user} 内部异常: {exc}", user=user)
            with self.lock:
                item = self._find_item(item_id)
                if item is not None:
                    item["status"] = "failed"
                    item["progress"] = 100
                    item["error"] = _redact_log_text(f"内部错误: {exc}")
                    item.pop("_retryFailureIds", None)
                    item.pop("_activeRetryFailureIds", None)
                self.processes.pop(item_id, None)
                self.mark_dirty()

    def _run_item(
        self,
        item_id: int,
        user: str,
        failure_ids: list[int],
        settings: dict,
    ) -> None:
        with self.lock:
            item = self._find_item(item_id)
            if item is None:
                return
            output = settings["output"]
            flat = settings.get("layout") == "flat"
            task_kind = item.get("taskKind") or "account"
            target_url = str(item.get("targetUrl") or "").strip()
            include_quoted = bool(item.get("includeQuoted"))

        targets: list[tuple[str, list[int]]] = []
        if failure_ids:
            groups: dict[str | None, list[int]] = {}
            for failure_id in failure_ids:
                failure = self._find_failure(failure_id)
                if not failure:
                    continue
                groups.setdefault(failure.get("tweetId") or None, []).append(failure_id)
            for tweet_id, ids in groups.items():
                if tweet_id:
                    target = f"https://x.com/{user}/status/{tweet_id}"
                elif task_kind == "tweet" and target_url:
                    target = target_url
                else:
                    target = f"https://x.com/{user}" + ("/media" if settings["mediaOnly"] else "")
                targets.append((target, ids))
        elif task_kind == "tweet" and target_url:
            targets.append((target_url, []))
        else:
            target = f"https://x.com/{user}" + ("/media" if settings["mediaOnly"] else "")
            targets.append((target, []))

        new_failures: list[dict] = []
        run_stats = {"newFiles": 0, "skippedFiles": 0, "recentMedia": [], "diskPaused": False}
        ok = True
        for target, ids in targets:
            with self.lock:
                current = self._find_item(item_id)
                if current is None or current.get("_stopped") or current.get("_diskPaused"):
                    if current is not None and current.get("_diskPaused"):
                        run_stats["diskPaused"] = True
                    break
            target_ok, failures, stats = self._run_gallery(
                item_id, user, target, settings,
                is_tweet="/status/" in target,
                include_quoted=include_quoted,
            )
            ok = ok and target_ok
            run_stats["newFiles"] += int(stats.get("newFiles") or 0)
            run_stats["skippedFiles"] += int(stats.get("skippedFiles") or 0)
            if stats.get("recentMedia"):
                run_stats["recentMedia"] = stats["recentMedia"]
            if stats.get("diskPaused"):
                run_stats["diskPaused"] = True
                for failure in failures:
                    if not any(
                        known["user"].lower() == failure["user"].lower()
                        and known["name"] == failure["name"]
                        for known in new_failures
                    ):
                        failure["_retryIds"] = ids
                        new_failures.append(failure)
                break
            for failure in failures:
                if not any(
                    known["user"].lower() == failure["user"].lower()
                    and known["name"] == failure["name"]
                    for known in new_failures
                ):
                    failure["_retryIds"] = ids
                    new_failures.append(failure)

        with self.lock:
            item = self._find_item(item_id)
            if item is None:
                return
            stage_synced_cnt = int(item.pop("_stageSyncedCount", 0) or 0)
            if stage_synced_cnt > 0:
                run_stats["newFiles"] += stage_synced_cnt
            if item.pop("_stopped", False):
                item["status"] = "paused"
                item["error"] = None
                item["retryOnly"] = False
                item.pop("_retryFailureIds", None)
                item.pop("_activeRetryFailureIds", None)
                item.pop("_diskPaused", None)
                item["newFiles"] = int(run_stats["newFiles"])
                item["skippedFiles"] = int(run_stats["skippedFiles"])
                item["files"] = count_user_files(Path(output), user, flat)
                self.processes.pop(item_id, None)
                self.mark_dirty()
                return

            has_disk_full_failure = any(f.get("reason") == "disk_full" for f in new_failures)
            if run_stats["diskPaused"] or item.pop("_diskPaused", False) or has_disk_full_failure:
                for failure in new_failures:
                    if failure.get("reason") == "disk_full":
                        self._add_failure_locked(item, failure)
                active_fids = list(item.pop("_activeRetryFailureIds", []))
                if active_fids:
                    existing_rids = list(item.get("_retryFailureIds") or [])
                    for fid in active_fids:
                        if fid not in existing_rids:
                            existing_rids.append(fid)
                    item["_retryFailureIds"] = existing_rids
                    for f in self.failures:
                        if f.get("id") in active_fids and f.get("status") == "queued":
                            f["status"] = "failed"
                local_files_count = count_user_files(Path(output), user, flat)
                try:
                    item["downloadedTotal"] = xdl.media_count(user)
                    item["recentMedia"] = xdl.recent_media(user, 6)
                except Exception:
                    item["downloadedTotal"] = int(item.get("downloadedTotal") or local_files_count)
                item["files"] = max(local_files_count, int(item.get("downloadedTotal") or 0))
                item["newFiles"] = int(run_stats["newFiles"])
                item["skippedFiles"] = int(run_stats["skippedFiles"])
                item["status"] = "paused_disk_full"
                item["resumeFullScan"] = True
                item["retryOnly"] = False
                disk_note = next(
                    (f.get("note") for f in new_failures if f.get("reason") == "disk_full" and f.get("note")),
                    self.disk_pause_reason or "磁盘空间不足，已暂停等待云盘同步释放",
                )
                item["error"] = _redact_log_text(str(disk_note))
                item["failedCount"] = len(self._pending_for(item["id"]))
                self._sync_round_summary_locked()
                self._enter_disk_full_pause_locked(reason=item["error"], trigger_sync=True)
                self.processes.pop(item_id, None)
                self.mark_dirty()
                return

            item.pop("_activeRetryFailureIds", None)
            recovered = 0
            if failure_ids:
                by_name = {failure["name"]: failure for failure in new_failures}
                for failure_id in failure_ids:
                    failure = self._find_failure(failure_id)
                    if not failure:
                        continue
                    replacement = by_name.pop(failure["name"], None)
                    if replacement is None:
                        file_path = (Path(output) / failure["name"]) if flat else (Path(output) / user / failure["name"])
                        account_level = failure["name"].startswith("@")
                        if file_path.exists() or (account_level and ok):
                            failure["status"] = "done"
                            recovered += 1
                            continue
                    if replacement:
                        failure["reason"] = replacement["reason"]
                        failure["note"] = replacement["note"]
                    failure["status"] = "failed"
                    failure["round"] = self.round
                for replacement in by_name.values():
                    self._add_failure_locked(item, replacement)
            else:
                for failure in new_failures:
                    self._add_failure_locked(item, failure)
                if ok and not new_failures:
                    for failure in self.failures:
                        if (
                            failure.get("ownerId") == item["id"]
                            and failure.get("status") in {"failed", "queued"}
                        ):
                            failure["status"] = "done"
                            recovered += 1

            local_files_count = count_user_files(Path(output), user, flat)
            item["recentFiles"] = recent_files(
                Path(output) if flat else (Path(output) / user),
                user=user,
                flat=flat,
            )
            try:
                item["downloadedTotal"] = xdl.media_count(user)
                item["recentMedia"] = xdl.recent_media(user, 6)
            except Exception:
                item["downloadedTotal"] = int(item.get("downloadedTotal") or local_files_count)
                if run_stats["recentMedia"]:
                    item["recentMedia"] = run_stats["recentMedia"]
            item["files"] = max(local_files_count, int(item.get("downloadedTotal") or 0))
            item["newFiles"] = int(run_stats["newFiles"])
            item["skippedFiles"] = int(run_stats["skippedFiles"])
            item["lastRunAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
            item["progress"] = 100
            item["retryOnly"] = False
            item.pop("_retryFailureIds", None)
            pending = self._pending_for(item["id"])
            item["failedCount"] = len(pending)
            if pending:
                item["status"] = "failed"
                item["error"] = pending[0].get("note") or REASON_LABELS.get(
                    pending[0].get("reason"), "下载失败"
                )
            elif ok:
                item["status"] = "done"
                item["error"] = None
                item.pop("resumeFullScan", None)
            else:
                item["status"] = "failed"
                item["error"] = "下载失败"

            self.round_stats["files"] += int(run_stats["newFiles"])
            self.round_stats["skipped"] += int(run_stats["skippedFiles"])
            if item["status"] == "done":
                self.round_stats["ok"] += 1
                done_prefix = "单条推文完成" if task_kind == "tweet" else "完成"
                self.add_log(
                    "ok",
                    f"@{user} {done_prefix}：新增 {item['newFiles']} · 跳过 {item['skippedFiles']} · 累计 {item['downloadedTotal']} 个媒体",
                    user=user,
                )
            else:
                self.round_stats["failed"] += 1
                self.add_log("error", f"@{user} 结束，存在 {item['failedCount'] or 1} 项失败", user=user)
            if recovered:
                item["retried"] = True
            self._sync_round_summary_locked()
            deferred = item.pop("_deferredRetryIds", None)
            if deferred:
                item["_retryFailureIds"] = deferred
                item["status"] = "waiting"
                item["retryOnly"] = True
            self.processes.pop(item_id, None)
            self.mark_dirty()

        if settings.get("cloudSyncEnabled") and (run_stats["newFiles"] > 0 or local_files_count > 0):
            self._enqueue_auto_cloud_sync(user)

    def _resolve_gallery_env(self, settings: dict) -> tuple[str | None, str | None, str | None]:
        """Resolve (cookies_config, proxy, error_message) from settings."""
        cookies_source = settings.get("cookiesSource", "file")
        cookies_browser = settings.get("cookiesBrowser", "chrome")
        if cookies_source == "browser":
            if cookies_browser not in xdl.SUPPORTED_BROWSERS:
                return None, None, f"不支持的浏览器 Cookie 来源: {cookies_browser}"
            cookies_config = f"cookies-from-browser:{cookies_browser}"
        else:
            cookies = Path(settings["cookies"])
            if not cookies.is_file():
                return None, None, f"Cookie 文件不存在: {cookies}"
            cookies_config = str(cookies)

        proxy, _ = _resolve_proxy_from_settings(settings)
        return cookies_config, proxy, None

    def _run_gallery(
        self,
        item_id: int,
        user: str,
        target: str,
        settings: dict,
        is_tweet: bool,
        include_quoted: bool = False,
    ) -> tuple[bool, list[dict], dict]:
        empty_stats = {"newFiles": 0, "skippedFiles": 0, "recentMedia": [], "diskPaused": False}
        disk_info = self._get_disk_usage_info()
        if self.disk_paused or disk_info.get("lowSpace"):
            reason_msg = (
                self.disk_pause_reason
                or f"磁盘剩余 {human_size(disk_info['freeBytes'])} 低于安全预留 {human_size(disk_info['reserveBytes'])}"
            )
            self._handle_disk_full_during_item(item_id, user, reason_msg, record_failure=False)
            return False, [], {**empty_stats, "diskPaused": True}

        cookies_config, proxy, env_err = self._resolve_gallery_env(settings)
        if env_err:
            return False, [{
                "user": user,
                "name": f"@{user} 账号级失败",
                "reason": "config_error",
                "note": env_err,
                "tweetId": None,
                "size": "—",
            }], empty_stats

        output_dir = Path(settings["output"])
        flat_layout = settings.get("layout") == "flat"
        media_dir = output_dir if flat_layout else (output_dir / user)
        try:
            media_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            err_note = _redact_log_text(f"无法创建输出目录: {exc}")
            if is_disk_full_error(exc):
                self._handle_disk_full_during_item(item_id, user, err_note, record_failure=True)
                return False, [], {**empty_stats, "diskPaused": True}
            return False, [{
                "user": user,
                "name": f"@{user} 账号级失败",
                "reason": "config_error",
                "note": err_note,
                "tweetId": None,
                "size": "—",
            }], empty_stats

        with self.lock:
            cur_item = self._find_item(item_id)
            resume_full_scan = bool(cur_item and cur_item.get("resumeFullScan"))
        media_type = xdl.normalize_media_type(settings.get("mediaType"))
        max_duration = effective_max_duration(settings)
        args = SimpleNamespace(
            proxy=proxy,
            media_only=bool(settings.get("mediaOnly")) and not is_tweet,
            limit=settings.get("limit") or 0,
            incremental=bool(settings.get("incremental", True)),
            stop_after_skips=0 if resume_full_scan else int(settings.get("stopAfterSkips") or 0),
            media_type=media_type,
            max_duration=max_duration,
            quoted=bool(include_quoted),
        )
        backfill_key = f"{user.lower()}|{str(media_dir).lower()}"
        if backfill_key not in self.backfilled:
            self.backfilled.add(backfill_key)
            try:
                xdl.backfill_directory(media_dir, user)
            except Exception as exc:
                self.backfilled.discard(backfill_key)
                if is_disk_full_error(exc):
                    self._handle_disk_full_during_item(item_id, user, f"归档数据库写入失败: {exc}", record_failure=True)
                    return False, [], {**empty_stats, "diskPaused": True}
        before = xdl.snapshot_file_map(media_dir)
        config_path = Path(tempfile.gettempdir()) / f"xdl_gui_{user.replace('/', '_')}_{os.getpid()}_{time.time_ns()}.json"
        log_path = config_path.with_suffix(".log")
        try:
            config = xdl.build_config(user, str(output_dir), cookies_config, args)
            proxy_has_creds = _prepare_gallery_config(config_path, config, proxy)
        except Exception as exc:
            for path in (config_path, log_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            if is_disk_full_error(exc):
                self._handle_disk_full_during_item(item_id, user, f"写入下载配置失败: {exc}", record_failure=True)
                return False, [], {**empty_stats, "diskPaused": True}
            return False, [{
                "user": user,
                "name": f"@{user} 账号级失败",
                "reason": "config_error",
                "note": _redact_log_text(f"准备下载配置失败: {exc}"),
                "tweetId": None,
                "size": "—",
            }], empty_stats
        cmd = [
            sys.executable, "-m", "gallery_dl",
            "--config", str(config_path),
            "--write-log", str(log_path),
            "-d", str(media_dir),
        ]
        if proxy and not proxy_has_creds:
            cmd.extend(["--proxy", proxy])
        if settings.get("limit") and not is_tweet:
            cmd.extend(["--range", f"1-{settings['limit']}"])
        cmd.append(target)

        env = dict(os.environ)
        env["PYTHONIOENCODING"] = "utf-8"
        process = None
        lines: list[str] = []
        last_scan = 0.0
        try:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
            with self.lock:
                self.processes[item_id] = process
            if process.stdout:
                for line in process.stdout:
                    stripped = _redact_log_text(clean_line(line))
                    if stripped:
                        lines.append(stripped)
                        if len(lines) > 4000:
                            lines = lines[-2500:]
                        self.add_log(classify_log_line(stripped), stripped, user=user)
                        if is_disk_full_error(stripped):
                            self._handle_disk_full_during_item(item_id, user, stripped, record_failure=True)
                            try:
                                process.terminate()
                            except OSError:
                                pass
                            break
                        if self._check_disk_backpressure():
                            try:
                                process.terminate()
                            except OSError:
                                pass
                            break
                        with self.lock:
                            item = self._find_item(item_id)
                            if item is None or item.get("_stopped") or item.get("_diskPaused"):
                                process.terminate()
                                break
                            elapsed = time.time() - item.get("_startedAt", time.time())
                            item["progress"] = min(92, 3 + elapsed * 1.6)
                            if time.time() - last_scan > 1.5:
                                item["files"] = count_user_files(output_dir, user, flat_layout)
                                last_scan = time.time()
            returncode = process.wait()
        except Exception as exc:
            err_line = f"[xdl][error] {exc}"
            lines.append(err_line)
            self.add_log("error", err_line, user=user)
            if is_disk_full_error(exc):
                self._handle_disk_full_during_item(item_id, user, str(exc), record_failure=True)
            returncode = 1
        finally:
            with self.lock:
                self.processes.pop(item_id, None)
            if log_path.exists():
                try:
                    log_text = log_path.read_text(encoding="utf-8", errors="replace")
                    lines.extend(
                        clean_line(line) for line in log_text.splitlines()
                        if clean_line(line)
                    )
                except OSError:
                    pass
            for path in (config_path, log_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass

        with self.lock:
            item = self._find_item(item_id)
            stopped = bool(item and item.get("_stopped"))
            disk_paused_item = bool(item and item.get("_diskPaused"))
        if stopped or disk_paused_item:
            try:
                new_files = xdl.collect_new_files(media_dir, user, before)
            except Exception:
                new_files = []
            try:
                total_media = xdl.media_count(user)
                recent_media_list = xdl.recent_media(user, 6)
            except Exception:
                total_media = 0
                recent_media_list = []
            return True, [], {
                "newFiles": len(new_files),
                "skippedFiles": 0,
                "totalMedia": total_media,
                "recentMedia": recent_media_list,
                "diskPaused": disk_paused_item,
            }

        failures = parse_failures(
            "\n".join(lines), user, str(output_dir), returncode, flat=flat_layout
        )
        try:
            new_files = xdl.collect_new_files(media_dir, user, before)
        except Exception as exc:
            new_files = []
            if is_disk_full_error(exc):
                self._handle_disk_full_during_item(item_id, user, f"记录下载档案失败: {exc}", record_failure=True)
                return False, [{
                    "user": user,
                    "name": f"@{user} 账号级失败",
                    "reason": "disk_full",
                    "note": _redact_log_text(f"记录下载档案失败: {exc}"),
                    "tweetId": None,
                    "size": "—",
                }], {**empty_stats, "diskPaused": True}
        skipped = xdl.count_skipped_from_log("\n".join(lines))
        try:
            summary = xdl.media_summary(user)
            recent = xdl.recent_media(user, 6)
        except Exception:
            summary = {"media": 0}
            recent = []
        stats = {
            "newFiles": len(new_files),
            "skippedFiles": skipped,
            "totalMedia": int(summary.get("media") or 0),
            "recentMedia": recent,
            "diskPaused": False,
        }
        has_filter = media_type != "all" or max_duration > 0
        with self.lock:
            cur_item = self._find_item(item_id)
            stage_synced_cnt = int(cur_item.get("_stageSyncedCount", 0) or 0) if cur_item else 0
        if (
            returncode == 0
            and not failures
            and not is_tweet
            and count_user_files(output_dir, user, flat_layout) == 0
        ):
            if skipped > 0 or len(new_files) > 0 or stage_synced_cnt > 0 or int(stats.get("totalMedia") or 0) > 0:
                self.add_log(
                    "info",
                    f"@{user} 增量检查完成，暂无新增媒体（已跳过 {skipped} 条，累计归档 {stats['totalMedia']} 个）",
                    user=user,
                )
                return True, [], stats
            if has_filter:
                self.add_log(
                    "warn",
                    f"@{user} 已扫描完成，当前筛选条件（{describe_filter(settings) or '媒体过滤'}）下没有匹配媒体",
                    user=user,
                )
                return True, [], stats
            failures.append({
                "user": user,
                "name": f"@{user} 账号级失败",
                "reason": "network",
                "note": "未获取到任何文件：账号不存在、没有媒体，或链接不可用",
                "tweetId": None,
                "size": "—",
            })
        return returncode == 0 and not failures, failures, stats

    def _probe_tweet_with_gallery_dl(self, target_url: str, settings: dict) -> dict:
        """Inspect tweet and quoted-tweet metadata using gallery-dl --dump-json."""
        cookies_config, proxy, env_err = self._resolve_gallery_env(settings)
        if env_err:
            return {"error": env_err, "tweets": {}, "order": []}

        probe_args = SimpleNamespace(
            proxy=proxy,
            media_only=False,
            limit=0,
            incremental=False,
            stop_after_skips=0,
            media_type="all",
            max_duration=0,
            quoted=True,
            text_tweets=True,
        )
        config = xdl.build_config("probe", str(settings.get("output") or xdl.DEFAULT_OUTPUT_DIR), cookies_config, probe_args)
        twitter_cfg = config.get("extractor", {}).get("twitter", {})
        twitter_cfg["replies"] = False
        twitter_cfg["pinned"] = False
        twitter_cfg["retweets"] = False
        twitter_cfg["cards"] = False
        config.pop("archive", None)
        config["skip"] = False
        if isinstance(config.get("output"), dict):
            config["output"]["skip"] = False

        config_path = Path(tempfile.gettempdir()) / f"xdl_probe_{os.getpid()}_{time.time_ns()}.json"
        entries: list = []
        probe_err: str | None = None
        try:
            proxy_has_creds = _prepare_gallery_config(config_path, config, proxy)
            cmd = [
                sys.executable, "-m", "gallery_dl",
                "--config", str(config_path),
                "--dump-json",
            ]
            if proxy and not proxy_has_creds:
                cmd.extend(["--proxy", proxy])
            cmd.append(target_url)
            env = dict(os.environ)
            env["PYTHONIOENCODING"] = "utf-8"
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                env=env,
            )
            raw_out = (proc.stdout or "").strip()
            if raw_out:
                try:
                    parsed_out = json.loads(raw_out)
                    if isinstance(parsed_out, list):
                        entries = parsed_out
                except json.JSONDecodeError:
                    for line in raw_out.splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            item = json.loads(line)
                            if isinstance(item, list):
                                entries.append(item)
                        except json.JSONDecodeError:
                            continue
            if proc.returncode != 0 and not entries:
                err_tail = _redact_log_text(clean_line((proc.stderr or "")[-260:]))
                probe_err = err_tail or f"gallery-dl 探测退出码 {proc.returncode}"
        except Exception as exc:
            probe_err = _redact_log_text(str(exc))
        finally:
            try:
                config_path.unlink(missing_ok=True)
            except OSError:
                pass

        tweets: dict[str, dict] = {}
        order: list[str] = []
        for entry in entries:
            if not isinstance(entry, list) or len(entry) < 2 or not isinstance(entry[-1], dict):
                continue
            meta = entry[-1]
            tid = str(meta.get("tweet_id") or "").strip()
            if not tid:
                continue
            author_obj = meta.get("author") if isinstance(meta.get("author"), dict) else {}
            user_obj = meta.get("user") if isinstance(meta.get("user"), dict) else {}
            author = str(author_obj.get("name") or user_obj.get("name") or "").strip().lstrip("@")
            quote_id_raw = meta.get("quote_id")
            quote_id = str(quote_id_raw).strip() if quote_id_raw not in {None, 0, "0", ""} else ""
            retweet_id_raw = meta.get("retweet_id")
            retweet_id = str(retweet_id_raw).strip() if retweet_id_raw not in {None, 0, "0", ""} else ""
            quote_by_raw = meta.get("quote_by")
            quote_by = ""
            if isinstance(quote_by_raw, dict):
                quote_by = str(quote_by_raw.get("name") or "").strip().lstrip("@")
            elif isinstance(quote_by_raw, str):
                quote_by = quote_by_raw.strip().lstrip("@")

            rec = tweets.get(tid)
            if rec is None:
                rec = {
                    "tweetId": tid,
                    "author": author,
                    "hasMedia": False,
                    "hasVideo": False,
                    "quoteId": quote_id,
                    "retweetId": retweet_id,
                    "quoteBy": quote_by,
                }
                tweets[tid] = rec
                order.append(tid)
            elif not rec["author"] and author:
                rec["author"] = author
            if quote_id and not rec["quoteId"]:
                rec["quoteId"] = quote_id
            if retweet_id and not rec["retweetId"]:
                rec["retweetId"] = retweet_id
            if quote_by and not rec["quoteBy"]:
                rec["quoteBy"] = quote_by
            if entry[0] == 3:
                rec["hasMedia"] = True
                if str(meta.get("type") or "").lower() in {"video", "animated_gif"}:
                    rec["hasVideo"] = True

        return {"error": probe_err, "tweets": tweets, "order": order}

    def _get_cached_shortcut_inspect(self, tweet_id: str) -> dict | None:
        now = time.monotonic()
        with self.lock:
            entry = self._shortcut_inspect_cache.get(f"tweet:{tweet_id}")
            if not entry:
                return None
            ts, data = entry
            if now - ts > 600:
                self._shortcut_inspect_cache.pop(f"tweet:{tweet_id}", None)
                return None
            return dict(data)

    def _store_cached_shortcut_inspect(self, tweet_id: str, data: dict) -> None:
        now = time.monotonic()
        with self.lock:
            stale = [k for k, (ts, _) in self._shortcut_inspect_cache.items() if now - ts > 600]
            for k in stale:
                self._shortcut_inspect_cache.pop(k, None)
            if len(self._shortcut_inspect_cache) >= 100:
                oldest_key = min(self._shortcut_inspect_cache, key=lambda k: self._shortcut_inspect_cache[k][0])
                self._shortcut_inspect_cache.pop(oldest_key, None)
            self._shortcut_inspect_cache[f"tweet:{tweet_id}"] = (now, dict(data))

    def inspect_shortcut_url(self, raw_url: str, *, use_cache: bool = True) -> dict:
        """Analyze a shared X link so iOS Shortcuts knows whether to prompt for scope."""
        with self.lock:
            settings = dict(self.settings)
        proxy, proxy_mode = _resolve_proxy_from_settings(settings)
        parsed = _parse_shortcut_input(raw_url, proxy=proxy, proxy_mode=proxy_mode)
        if parsed["kind"] == "account":
            target_user = parsed["targetUser"]
            return {
                "ok": True,
                "status": "ok",
                "kind": "account",
                "url": parsed["url"],
                "targetUser": target_user,
                "tweetUser": None,
                "quotedUser": None,
                "tweetId": None,
                "quotedTweetId": None,
                "quotedUrl": None,
                "singleTargetUser": target_user,
                "singleTargetTweetId": None,
                "singleTargetUrl": parsed["url"],
                "singleIncludeQuoted": False,
                "needsScopeChoice": False,
                "isQuote": "no",
                "scopeOptions": [],
                "durationOptions": list(SHORTCUT_DURATION_OPTIONS),
                "defaultScope": "account",
                "summary": f"@{target_user} 主页（直接下载全部媒体）",
            }

        tweet_id = parsed["tweetId"]
        if use_cache:
            cached = self._get_cached_shortcut_inspect(tweet_id)
            if cached is not None:
                return cached

        probe = self._probe_tweet_with_gallery_dl(parsed["url"], settings)
        tweets = probe.get("tweets") or {}
        order = probe.get("order") or []
        outer = tweets.get(tweet_id)

        quoted_entry = None
        for tid in order:
            if tid != tweet_id:
                cand = tweets[tid]
                if not cand.get("retweetId"):
                    quoted_entry = cand
                    break

        is_quote = bool(
            quoted_entry
            or (outer and outer.get("quoteId"))
            or any(rec.get("quoteBy") for rec in tweets.values())
        )
        tweet_user = (outer and outer.get("author")) or parsed.get("urlUser") or ""
        quoted_user = (quoted_entry and quoted_entry.get("author")) or ""
        quoted_tid = (quoted_entry and quoted_entry.get("tweetId")) or (outer and outer.get("quoteId")) or None
        quoted_url = f"https://x.com/{quoted_user}/status/{quoted_tid}" if (quoted_user and quoted_tid) else None

        if is_quote and quoted_user and (
            (quoted_entry and quoted_entry.get("hasMedia"))
            or not (outer and outer.get("hasMedia"))
        ):
            preferred_creator = quoted_user
        else:
            preferred_creator = tweet_user or quoted_user

        if not preferred_creator:
            detail = probe.get("error") or "无法识别推文作者，请检查服务器 Cookie 与网络状态"
            raise ValueError(f"推文信息解析失败：{detail}")

        if is_quote:
            needs_scope = True
            is_quote_str = "yes"
            scope_options = [
                "只下载这个链接的",
                f"下载 @{preferred_creator} 全部媒体",
            ]
            if (
                quoted_entry
                and quoted_entry.get("hasMedia")
                and not (outer and outer.get("hasMedia"))
                and quoted_user
                and quoted_tid
            ):
                single_target_user = quoted_user
                single_target_tweet_id = quoted_tid
                single_target_url = f"https://x.com/{quoted_user}/status/{quoted_tid}"
                single_include_quoted = False
            else:
                single_target_user = tweet_user or preferred_creator
                single_target_tweet_id = tweet_id
                single_target_url = f"https://x.com/{single_target_user}/status/{tweet_id}"
                single_include_quoted = True
            summary = f"引用转发（原作者 @{preferred_creator}）"
        else:
            needs_scope = False
            is_quote_str = "no"
            scope_options = []
            single_target_user = preferred_creator
            single_target_tweet_id = tweet_id
            single_target_url = f"https://x.com/{preferred_creator}/status/{tweet_id}"
            single_include_quoted = False
            summary = f"普通推文 @{preferred_creator}（直接下载全部媒体）"

        result = {
            "ok": True,
            "status": "ok",
            "kind": "tweet",
            "url": parsed["url"],
            "targetUser": preferred_creator,
            "tweetUser": tweet_user or None,
            "quotedUser": quoted_user or None,
            "tweetId": tweet_id,
            "quotedTweetId": quoted_tid,
            "quotedUrl": quoted_url,
            "singleTargetUser": single_target_user,
            "singleTargetTweetId": single_target_tweet_id,
            "singleTargetUrl": single_target_url,
            "singleIncludeQuoted": single_include_quoted,
            "needsScopeChoice": needs_scope,
            "isQuote": is_quote_str,
            "scopeOptions": scope_options,
            "durationOptions": list(SHORTCUT_DURATION_OPTIONS),
            "defaultScope": "account",
            "summary": summary,
        }
        if tweets:
            self._store_cached_shortcut_inspect(tweet_id, result)
        return result

    def submit_shortcut_task(self, payload: dict) -> dict:
        """Apply global duration filter, enqueue account or single tweet, and start async."""
        raw_url = str(payload.get("url") or "").strip()
        scope_choice = str(payload.get("scopeChoice") or "").strip()
        duration_choice = str(payload.get("durationChoice") or "").strip()
        custom_duration = str(payload.get("customDuration") or "").strip()

        with self.lock:
            base_settings = dict(self.settings)
        proxy, proxy_mode = _resolve_proxy_from_settings(base_settings)
        parsed = _parse_shortcut_input(raw_url, proxy=proxy, proxy_mode=proxy_mode)
        dur_enabled, max_dur = _parse_shortcut_duration(duration_choice, custom_duration)

        settings_patch: dict = {
            "mediaType": "all",
            "durationFilterEnabled": bool(dur_enabled),
        }
        if dur_enabled:
            settings_patch["maxVideoDuration"] = int(max_dur)
        filt_label = describe_filter({**base_settings, **settings_patch})

        want_single_tweet = parsed["kind"] == "tweet" and (
            scope_choice.startswith("只下载")
            or scope_choice.lower() in {"tweet", "single", "this", "only"}
        )

        inspected: dict | None = None
        if parsed["kind"] == "tweet":
            inspected = self._get_cached_shortcut_inspect(parsed["tweetId"])

        handle_match = re.search(r"@([A-Za-z0-9_]{1,15})", scope_choice)
        chosen_handle = handle_match.group(1) if handle_match else ""

        single_tweet_id = ""
        single_url = ""
        include_quoted = False

        if want_single_tweet:
            if inspected is None and not parsed.get("urlUser"):
                inspected = self.inspect_shortcut_url(raw_url)
            if inspected is not None:
                target_user = inspected.get("singleTargetUser") or inspected.get("targetUser")
                single_tweet_id = str(inspected.get("singleTargetTweetId") or parsed["tweetId"])
                single_url = inspected.get("singleTargetUrl") or parsed["url"]
                include_quoted = bool(inspected.get("singleIncludeQuoted"))
            else:
                target_user = parsed.get("urlUser") or chosen_handle
                single_tweet_id = str(parsed["tweetId"])
                single_url = f"https://x.com/{target_user}/status/{single_tweet_id}" if target_user else parsed["url"]
                include_quoted = True
            if not target_user or not USER_RE.fullmatch(str(target_user)):
                raise ValueError("无法识别推文所属博主用户名")
        else:
            if parsed["kind"] == "account":
                target_user = parsed["targetUser"]
            elif chosen_handle and USER_RE.fullmatch(chosen_handle):
                target_user = chosen_handle
            elif inspected and inspected.get("targetUser"):
                target_user = inspected["targetUser"]
            elif parsed.get("urlUser"):
                target_user = parsed["urlUser"]
            else:
                inspected = self.inspect_shortcut_url(raw_url)
                target_user = inspected.get("targetUser") or ""

            if not target_user or not USER_RE.fullmatch(str(target_user)):
                raise ValueError("无法识别博主用户名")

        # Update global settings only after link resolution & validation succeed
        self.update_settings(settings_patch)

        with self.lock:
            was_paused = bool(self.paused)

        if want_single_tweet:
            with self.lock:
                existing_item = next(
                    (
                        item for item in self.queue
                        if item.get("taskKind") == "tweet"
                        and str(item.get("tweetId") or "") == str(single_tweet_id)
                    ),
                    None,
                )
                if existing_item is not None:
                    existing_item["user"] = target_user
                    existing_item["targetUrl"] = single_url
                    existing_item["includeQuoted"] = include_quoted
                    existing_item["settingsOverride"] = dict(settings_patch)
                    existing_item["filterSummary"] = filt_label
                    existing_item["displayNote"] = "单条推文"
                    if existing_item.get("status") != "active":
                        existing_item["status"] = "waiting"
                        existing_item["progress"] = 0
                        existing_item["error"] = None
                        existing_item["newFiles"] = 0
                        existing_item["skippedFiles"] = 0
                else:
                    item = {
                        "id": self.next_id,
                        "taskKind": "tweet",
                        "tweetId": str(single_tweet_id),
                        "targetUrl": single_url,
                        "includeQuoted": include_quoted,
                        "settingsOverride": dict(settings_patch),
                        "displayNote": "单条推文",
                        "user": target_user,
                        "status": "waiting",
                        "progress": 0,
                        "files": 0,
                        "error": None,
                        "failedCount": 0,
                        "retried": False,
                        "retryOnly": False,
                        "newFiles": 0,
                        "skippedFiles": 0,
                        "downloadedTotal": 0,
                        "filterSummary": filt_label,
                    }
                    try:
                        known = xdl.media_count(target_user)
                        item["files"] = known
                        item["downloadedTotal"] = known
                        item["recentMedia"] = xdl.recent_media(target_user, 6)
                    except Exception:
                        item["recentMedia"] = []
                    self.queue.append(item)
                    self.next_id += 1
                self.add_log(
                    "info",
                    f"[iOS 快捷指令] 已加入单条推文 @{target_user} ({single_tweet_id})"
                    + (f"（{filt_label}）" if filt_label else ""),
                    user=target_user,
                )
                self.mark_dirty()
            self._mirror_to_distributed_queue(
                target_user,
                tweet_id=single_tweet_id,
                tweet_url=single_url,
            )
        else:
            add_res = self.add_users([target_user])
            with self.lock:
                for item in self.queue:
                    if item.get("taskKind", "account") != "tweet" and item["user"].lower() == target_user.lower():
                        item["settingsOverride"] = dict(settings_patch)
                        item["filterSummary"] = filt_label
                        if item.get("status") in {"done", "failed", "paused"}:
                            item["status"] = "waiting"
                            item["progress"] = 0
                            item["error"] = None
                            item["newFiles"] = 0
                            item["skippedFiles"] = 0
                self.add_log(
                    "info",
                    f"[iOS 快捷指令] 已加入博主 @{target_user}"
                    + (f"（{filt_label}）" if filt_label else ""),
                    user=target_user,
                )
                self.mark_dirty()
            if add_res.get("added", 0) == 0:
                self._mirror_to_distributed_queue(target_user)

        if not was_paused:
            self.start(requeue_done=False, resume_paused=False)

        dur_text = f"视频 ≤ {xdl.format_duration(max_dur)}" if dur_enabled else "视频不限时长"
        mode_text = "单条推文" if want_single_tweet else "全部媒体"
        if was_paused:
            title = "XDL 已加入队列（暂停中）"
            message = f"@{target_user}（{mode_text} · 图片 + {dur_text}）已加入队列，调度暂停中"
        else:
            title = "XDL 已加入下载队列"
            message = f"@{target_user}（{mode_text} · 图片 + {dur_text}）已开始后台下载"
        return {
            "ok": True,
            "status": "success",
            "mode": "tweet" if want_single_tweet else "account",
            "user": target_user,
            "tweetId": str(single_tweet_id) if want_single_tweet else None,
            "paused": was_paused,
            "filterSummary": filt_label or "图片 + 视频（不限时长）",
            "title": title,
            "message": message,
            "state": self.snapshot(),
        }

    def submit_single_tweet_shortcut(self, payload: dict) -> tuple[int, dict]:
        """Enqueue a single tweet into central SQLite queue without adding to monitored accounts."""
        from xdl.config import load_config  # type: ignore
        from xdl.db import QueueStore  # type: ignore
        from xdl.single_tweet import submit_single_tweet  # type: ignore

        body = payload if isinstance(payload, dict) else {}
        raw_url = body.get("url")
        if raw_url in (None, ""):
            raw_url = body.get("tweet_url") or ""
        media_type = xdl.normalize_media_type(body.get("media_type") or body.get("mediaType") or "all")
        max_duration = self._parse_single_max_duration(body)

        cfg = load_config()
        store = QueueStore(cfg.queue_db_path)
        try:
            status_code, result = submit_single_tweet(
                store,
                raw_url,
                cfg=cfg,
                media_type=media_type,
                max_duration=max_duration,
            )
        finally:
            store.close()

        username = str(result.get("username") or "").strip()
        tweet_id = str(result.get("tweet_id") or "").strip()
        res_status = str(result.get("status") or "").strip()
        if res_status == "stored":
            log_msg = f"[单条推文] @{username} ({tweet_id}) 已在云端归档，直接返回 Drive 链接"
        elif result.get("already_exists"):
            log_msg = f"[单条推文] @{username} ({tweet_id}) 已在中央队列中 (task #{result.get('task_id')})"
        else:
            log_msg = f"[单条推文] 已异步入队 @{username} ({tweet_id}) (task #{result.get('task_id')})"
        self.add_log("info", log_msg, user=username or None)

        with self._worker_nodes_lock:
            self._worker_nodes_cache = (0.0, ("", False), {})
        return status_code, result

    def get_single_tweet_shortcut_status(
        self,
        *,
        tweet_id: str | None = None,
        raw_url: str | None = None,
    ) -> dict:
        """Query single-tweet download status and Google Drive URL from central SQLite store."""
        from xdl.config import load_config  # type: ignore
        from xdl.db import QueueStore  # type: ignore
        from xdl.single_tweet import get_single_tweet_status, parse_single_tweet_url  # type: ignore

        cfg = load_config()
        if not cfg.queue_db_path.is_file():
            tid_str = str(tweet_id or "").strip()
            url_str = str(raw_url or "").strip()
            resolved_tid = ""
            resolved_user = ""
            if url_str:
                parsed = parse_single_tweet_url(url_str)
                resolved_tid = str(getattr(parsed, "tweet_id", "") or "")
                resolved_user = str(getattr(parsed, "username", "") or "")
            if tid_str:
                if not re.fullmatch(r"\d{5,25}", tid_str):
                    raise ValueError("推文 ID 格式无效，请提供 5-25 位数字 ID")
                if resolved_tid and resolved_tid != tid_str:
                    raise ValueError("tweet_id 与 url 中的推文 ID 不一致")
                resolved_tid = tid_str
            if not resolved_tid:
                raise ValueError("请提供推文链接 url 或推文 ID tweet_id")
            return {
                "ok": True,
                "found": False,
                "tweet_id": resolved_tid,
                "username": resolved_user or None,
                "status": "not_found",
                "drive_url": None,
                "monitored": False,
                "source": "single",
            }

        store = QueueStore(cfg.queue_db_path)
        try:
            return get_single_tweet_status(
                store,
                tweet_id=tweet_id,
                raw_url=raw_url,
            )
        finally:
            store.close()

    # ---------- failures / rounds ----------

    def _find_item(self, item_id: int) -> dict | None:
        for item in self.queue:
            if item["id"] == item_id:
                return item
        return None

    def _find_failure(self, failure_id: int) -> dict | None:
        for failure in self.failures:
            if failure["id"] == failure_id:
                return failure
        return None

    def _pending_for(self, owner_id: int) -> list[dict]:
        return [
            failure for failure in self.failures
            if failure.get("ownerId") == owner_id
            and failure.get("status") in {"failed", "queued"}
        ]

    def _add_failure_locked(self, item: dict, failure: dict) -> dict:
        reason = str(failure.get("reason") or "network")
        is_disk_fault = reason == "disk_full"
        for existing in self.failures:
            if (
                existing.get("ownerId") == item["id"]
                and existing.get("name") == failure["name"]
                and existing.get("status") != "done"
            ):
                existing["reason"] = reason
                existing["note"] = failure["note"]
                existing["round"] = self.round
                existing["size"] = failure.get("size") or existing.get("size", "—")
                existing["status"] = "failed"
                if is_disk_fault:
                    existing["tries"] = int(existing.get("tries") or 0)
                elif int(existing.get("tries") or 0) <= 0:
                    existing["tries"] = 1
                return existing
        record = {
            "id": self.next_failure_id,
            "ownerId": item["id"],
            "user": item["user"],
            "name": failure["name"],
            "reason": reason,
            "note": failure["note"],
            "tries": 0 if is_disk_fault else 1,
            "status": "failed",
            "round": self.round,
            "size": failure.get("size") or "—",
            "tweetId": failure.get("tweetId"),
        }
        self.next_failure_id += 1
        self.failures.append(record)
        return record

    def _retry_central_single_tasks(self, task_ids: list[int]) -> int:
        """Reset failed/dead-letter tasks in central SQLite queue so they are rescheduled."""
        clean_ids = [int(tid) for tid in task_ids if int(tid) > 0]
        if not clean_ids:
            return 0
        from xdl.config import load_config  # type: ignore
        from xdl.db import QueueStore  # type: ignore

        cfg = load_config()
        if not cfg.queue_db_path.is_file():
            return 0
        store = QueueStore(cfg.queue_db_path)
        try:
            count = int(store.reset_failed_tasks_for_retry(task_ids=clean_ids, include_dead_letter=True))
        finally:
            store.close()
        if count > 0:
            with self._worker_nodes_lock:
                self._worker_nodes_cache = (0.0, ("", False), {})
            self.add_log("info", f"[单条推文] 已重置 {count} 个失败任务等待重新调度")
        return count

    def retry_failures(self, ids: list[int]) -> dict:
        raw_ids = {int(value) for value in ids}
        central_ids = sorted(-value for value in raw_ids if value < 0)
        wanted = {value for value in raw_ids if value > 0}
        central_queued = self._retry_central_single_tasks(central_ids) if central_ids else 0
        if not wanted:
            return {"queued": central_queued, "retriedCentral": central_queued, "diskFull": False}

        queued = 0
        blocked_disk_full = False
        info = self._get_disk_usage_info()
        with self.lock:
            if not self.running:
                self.round += 1
                self.round_stats = {"ok": 0, "failed": 0, "files": 0, "skipped": 0}
                self.round_summary = None
            for failure in self.failures:
                if failure["id"] not in wanted:
                    continue
                if failure.get("status") not in {"failed", "queued"}:
                    continue
                reason = str(failure.get("reason") or "")
                if reason in NON_RETRYABLE_REASONS:
                    continue
                if reason == "disk_full":
                    if self.disk_paused or info.get("lowSpace"):
                        blocked_disk_full = True
                        continue
                    failure["status"] = "queued"
                    # Disk faults never consume retry budget.
                    failure["tries"] = int(failure.get("tries") or 0)
                else:
                    if int(failure.get("tries", 1)) >= self.settings["maxRetries"]:
                        continue
                    if info.get("lowSpace"):
                        blocked_disk_full = True
                        continue
                    failure["status"] = "queued"
                    failure["tries"] = int(failure.get("tries", 1)) + 1
                item = self._find_item(failure["ownerId"])
                if item is None:
                    continue
                if item.get("status") == "active":
                    item.setdefault("_deferredRetryIds", []).append(failure["id"])
                else:
                    item.setdefault("_retryFailureIds", []).append(failure["id"])
                    item["status"] = "waiting"
                    if reason == "disk_full":
                        item["resumeFullScan"] = True
                item["retryOnly"] = True
                queued += 1
            if blocked_disk_full and queued == 0:
                self._enter_disk_full_pause_locked(
                    reason=f"磁盘剩余 {human_size(info['freeBytes'])} 低于安全预留 {human_size(info['reserveBytes'])}，暂缓重试并触发云盘同步",
                    free_bytes=info["freeBytes"],
                    reserve_bytes=info["reserveBytes"],
                    trigger_sync=True,
                )
                return {
                    "queued": central_queued,
                    "retriedCentral": central_queued,
                    "diskFull": True,
                    "error": "磁盘剩余空间不足，已暂停并触发云盘同步，空间恢复后可重试",
                }
            if queued:
                self.running = True
                self.paused = False
                if self.started_at is None:
                    self.started_at = time.time()
            self._sync_round_summary_locked()
            self.mark_dirty()
            total_queued = queued + central_queued
            result = {"queued": total_queued, "diskFull": blocked_disk_full}
            if central_ids:
                result["retriedCentral"] = central_queued
            return result

    def retry_account(self, user: str, item_id: int | None = None) -> dict:
        if item_id is not None and int(item_id) < 0:
            count = self._retry_central_single_tasks([-int(item_id)])
            return {"ok": True, "queued": count, "retriedCentral": count}
        info = self._get_disk_usage_info()
        with self.lock:
            item = self._find_item(int(item_id)) if item_id is not None else None
            if item is None:
                item = next(
                    (
                        entry for entry in self.queue
                        if entry.get("taskKind", "account") != "tweet"
                        and entry["user"].lower() == user.lower()
                    ),
                    None,
                )
            if item is None:
                item = next(
                    (entry for entry in self.queue if entry["user"].lower() == user.lower()),
                    None,
                )
            if item is None:
                return {"ok": False, "error": "账号不在队列中"}
            pending = self._pending_for(item["id"])
            if pending:
                result = self.retry_failures([failure["id"] for failure in pending])
                if not result.get("queued"):
                    return {
                        "ok": False,
                        "diskFull": bool(result.get("diskFull")),
                        "error": result.get("error") or "失败项已达上限或不可重试",
                    }
                return result
            if self.disk_paused or info.get("lowSpace"):
                self._enter_disk_full_pause_locked(
                    reason=f"磁盘剩余 {human_size(info['freeBytes'])} 低于安全预留 {human_size(info['reserveBytes'])}",
                    free_bytes=info["freeBytes"],
                    reserve_bytes=info["reserveBytes"],
                    trigger_sync=True,
                )
                return {"ok": False, "diskFull": True, "error": "磁盘空间不足，已暂停等待释放"}
            if not self.running:
                self.round += 1
                self.round_stats = {"ok": 0, "failed": 0, "files": 0, "skipped": 0}
                self.round_summary = None
            item["status"] = "waiting"
            item["progress"] = 0
            item["error"] = None
            item["retried"] = True
            item["filterSummary"] = describe_filter(self._effective_item_settings_locked(item))
            self.running = True
            self.paused = False
            if self.started_at is None:
                self.started_at = time.time()
            self.mark_dirty()
            return {"ok": True}

    def discard_failures(self, ids: list[int]) -> None:
        wanted = {int(value) for value in ids}
        with self.lock:
            self.failures = [
                failure for failure in self.failures
                if failure["id"] not in wanted
            ]
            for item in self.queue:
                item["failedCount"] = len(self._pending_for(item["id"]))
            self._sync_round_summary_locked()
            self.mark_dirty()

    def _finish_round(self) -> None:
        if self.paused or self.disk_paused:
            return
        if self.started_at:
            self.elapsed_base += int((time.time() - self.started_at) * 1000)
            self.started_at = None
        pending = [
            failure for failure in self.failures
            if failure.get("status") in {"failed", "queued"}
        ]
        retryable = [
            failure for failure in pending
            if is_failure_retryable(failure, self.settings["maxRetries"])
        ]
        self.round_summary = {
            "round": self.round,
            "okFiles": self.round_stats["files"],
            "skippedFiles": self.round_stats["skipped"],
            "okAccounts": self.round_stats["ok"],
            "failedFiles": len(pending),
            "retryable": len(retryable),
        }
        self.running = False
        self.paused = False
        self.add_log(
            "ok" if not pending else "warn",
            f"第 {self.round} 轮结束：新增 {self.round_stats['files']} 个文件 · 跳过 {self.round_stats['skipped']} 个 · 失败 {len(pending)} 个",
        )
        self.mark_dirty()
        if self.settings.get("autoRetry") and retryable:
            self.retry_failures([failure["id"] for failure in retryable])
        if self.settings.get("cloudSyncEnabled") and self._pending_cloud_users and not self.running:
            self._dispatch_pending_cloud_sync_locked()

    # ---------- Google Drive cloud sync (rclone) ----------

    def test_cloud_sync(self) -> dict:
        rclone_bin = shutil.which("rclone")
        if not rclone_bin:
            return {"ok": False, "error": "服务器尚未安装 rclone"}
        rc = self.probe_rclone(force=True)
        target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
        remote_name = target.split(":", 1)[0]
        if remote_name not in rc["remotes"]:
            return {
                "ok": False,
                "unconfigured": True,
                "remote": remote_name,
                "target": target,
                "error": f"尚未配置 Google Drive 远端 '{remote_name}'，请在服务器终端运行 bash /opt/X_Download/setup_gdrive.sh",
            }
        quota = None
        try:
            about = subprocess.run(
                [rclone_bin, "about", f"{remote_name}:", "--config", str(RCLONE_CONFIG_FILE), "--json"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if about.returncode == 0 and about.stdout.strip():
                data = json.loads(about.stdout)
                quota = {
                    "total": data.get("total"),
                    "used": data.get("used"),
                    "free": data.get("free"),
                    "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                with self.lock:
                    self.cloud_quota = dict(quota)
            else:
                lsd = subprocess.run(
                    [rclone_bin, "lsd", f"{remote_name}:", "--config", str(RCLONE_CONFIG_FILE), "--max-depth", "1"],
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                if lsd.returncode != 0:
                    err = clean_line(lsd.stderr or lsd.stdout or "连接测试失败")
                    return {"ok": False, "remote": remote_name, "target": target, "error": err}
        except subprocess.TimeoutExpired:
            return {"ok": False, "remote": remote_name, "target": target, "error": "连接 Google Drive 超时"}
        except Exception as exc:
            return {"ok": False, "remote": remote_name, "target": target, "error": str(exc)}

        folder_url = ""
        try:
            folder_url = self._resolve_root_folder_url(rclone_bin, target, force=False)
        except Exception:
            folder_url = self.cloud_folder_url
        try:
            verified_count = int(xdl.cloud_media_summary().get("files") or 0)
        except Exception:
            verified_count = 0

        self.add_log("ok", f"[cloud-sync] Google Drive ({remote_name}:) 连通性测试通过")
        self.mark_dirty()
        return {
            "ok": True,
            "remote": remote_name,
            "target": target,
            "quota": quota,
            "folderUrl": folder_url,
            "verifiedCount": verified_count,
            "message": f"Google Drive ({remote_name}:) 连接正常",
        }

    def _resolve_root_folder_url(self, rclone_bin: str, target: str, force: bool = False) -> str:
        with self.lock:
            if not force and self.cloud_folder_url and self.cloud_folder_target == target:
                return self.cloud_folder_url

        remote_name, path_part = target.split(":", 1)
        clean_path = path_part.strip("/")
        folder_url = ""
        if not clean_path:
            folder_url = "https://drive.google.com/drive/my-drive"
        else:
            if not force and self._is_gdrive_remote(remote_name):
                token = self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False)
                if token:
                    try:
                        fid = self._resolve_drive_root_folder_id(
                            remote_name, rclone_bin, target, _allow_rclone_fallback=False
                        )
                        if fid:
                            with self.lock:
                                if self.cloud_folder_url and self.cloud_folder_target == target:
                                    return self.cloud_folder_url
                    except Exception:
                        pass

            parent_path, leaf = (
                clean_path.rsplit("/", 1) if "/" in clean_path else ("", clean_path)
            )
            parent_target = f"{remote_name}:{parent_path}"
            ls_parent = subprocess.run(
                [
                    rclone_bin, "lsjson",
                    "--config", str(RCLONE_CONFIG_FILE),
                    "--dirs-only", "--no-modtime", "--no-mimetype",
                    parent_target,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=90,
            )
            if ls_parent.returncode == 0 and ls_parent.stdout.strip():
                for d in json.loads(ls_parent.stdout):
                    if isinstance(d, dict) and d.get("Name") == leaf and d.get("ID"):
                        folder_url = f"https://drive.google.com/drive/folders/{d['ID']}"
                        break

        with self.lock:
            if folder_url:
                self.cloud_folder_url = folder_url
                self.cloud_folder_target = target
            return self.cloud_folder_url

    @staticmethod
    def _parse_rclone_modtime(raw: str | None) -> str:
        text = str(raw or "").strip()
        if not text:
            return ""
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                dt = dt.astimezone()
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""

    def _drive_api_request(
        self,
        remote_name: str,
        rclone_bin: str,
        url: str,
        *,
        method: str = "GET",
        json_body: dict | None = None,
        headers: dict[str, str] | None = None,
        timeout: int = 30,
        raw: bool = False,
    ):
        token = self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False)
        if not token:
            raise RuntimeError(f"Google Drive 远端 '{remote_name}' 缺少有效访问令牌")

        for attempt in range(2):
            req_headers = dict(headers or {})
            req_headers["Authorization"] = f"Bearer {token}"
            data_bytes = None
            if json_body is not None:
                data_bytes = json.dumps(json_body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
            req = urllib.request.Request(
                url,
                data=data_bytes,
                headers=req_headers,
                method=method.upper(),
            )
            try:
                resp = urllib.request.urlopen(req, timeout=timeout)
                if raw:
                    return resp
                with resp:
                    raw_bytes = resp.read()
                    ctype = str(
                        (resp.headers.get("Content-Type") if resp.headers else "") or ""
                    ).lower()
                if not raw_bytes:
                    return {}
                if "application/json" in ctype or raw_bytes.lstrip()[:1] in (b"{", b"["):
                    return json.loads(raw_bytes.decode("utf-8"))
                return raw_bytes
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0:
                    try:
                        exc.close()
                    except Exception:
                        pass
                    refreshed = self._read_gdrive_access_token(
                        remote_name, rclone_bin, force_refresh=True
                    )
                    if refreshed:
                        token = refreshed
                        continue
                raise

    def _fetch_drive_quota(self, remote_name: str, rclone_bin: str) -> dict | None:
        url = "https://www.googleapis.com/drive/v3/about?fields=storageQuota"
        try:
            resp = self._drive_api_request(remote_name, rclone_bin, url, timeout=20)
            data = _coerce_json_response(resp)
        except Exception:
            return None
        sq = data.get("storageQuota") if isinstance(data, dict) else None
        if not isinstance(sq, dict):
            return None

        def _opt_int(val) -> int | None:
            text = str(val if val is not None else "").strip()
            return int(text) if text.isdigit() else None

        limit_val = _opt_int(sq.get("limit"))
        used_val = _opt_int(sq.get("usage")) or 0
        used_in_drive = _opt_int(sq.get("usageInDrive"))
        used_in_trash = _opt_int(sq.get("usageInDriveTrash"))
        free_val = max(0, limit_val - used_val) if limit_val is not None else None
        quota = {
            "total": limit_val,
            "used": used_val,
            "free": free_val,
            "usedInDrive": used_in_drive if used_in_drive is not None else used_val,
            "usedInTrash": used_in_trash if used_in_trash is not None else 0,
            "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self.lock:
            self.cloud_quota = dict(quota)
        self.mark_dirty()
        return dict(quota)

    def _get_rclone_remote_meta(self, remote_name: str) -> dict:
        meta = {
            "exists": False,
            "is_drive": False,
            "root_folder_id": "",
            "has_custom_client_id": False,
        }
        if not RCLONE_CONFIG_FILE.is_file():
            return meta
        cfg = configparser.ConfigParser(interpolation=None)
        try:
            cfg.read(str(RCLONE_CONFIG_FILE), encoding="utf-8")
        except Exception:
            return meta
        if not cfg.has_section(remote_name):
            return meta
        meta["exists"] = True
        meta["is_drive"] = cfg.get(remote_name, "type", fallback="").strip().lower() == "drive"
        meta["root_folder_id"] = cfg.get(remote_name, "root_folder_id", fallback="").strip()
        meta["has_custom_client_id"] = bool(cfg.get(remote_name, "client_id", fallback="").strip())
        return meta

    @staticmethod
    def _idle_cloud_progress() -> dict:
        return {
            "active": False,
            "mode": "idle",
            "phase": "idle",
            "phaseLabel": "",
            "target": "",
            "scope": "",
            "startedAt": None,
            "updatedAt": None,
            "elapsedSec": 0.0,
            "totalFiles": 0,
            "doneFiles": 0,
            "failedFiles": 0,
            "totalBytes": 0,
            "bytes": 0,
            "percent": 0.0,
            "speedBps": 0.0,
            "etaSec": None,
            "thumbsDone": 0,
            "thumbsTotal": 0,
            "reconcileDone": 0,
            "reconcileTotal": 0,
            "rateLimitHits": 0,
            "activeTransfers": [],
            "recentCompleted": [],
        }

    def _reset_cloud_progress(
        self,
        *,
        mode: str,
        phase: str,
        phase_label: str,
        target: str = "",
        scope: str = "",
    ) -> None:
        now = time.time()
        prog = self._idle_cloud_progress()
        prog.update({
            "active": True,
            "mode": mode,
            "phase": phase,
            "phaseLabel": phase_label,
            "target": target,
            "scope": scope,
            "startedAt": now,
            "updatedAt": now,
        })
        with self.lock:
            self.cloud_sync_progress = prog

    def _update_cloud_progress(self, **patch) -> None:
        now = time.time()
        with self.lock:
            prog = self.cloud_sync_progress
            prog.update(patch)
            prog["updatedAt"] = now
            started = prog.get("startedAt")
            if started:
                prog["elapsedSec"] = round(max(0.0, now - float(started)), 1)

    def _is_gdrive_remote(self, remote_name: str) -> bool:
        return bool(self._get_rclone_remote_meta(remote_name)["is_drive"])

    def _resolve_drive_root_folder_id(
        self,
        remote_name: str,
        rclone_bin: str,
        target: str,
        *,
        _allow_rclone_fallback: bool = True,
    ) -> str:
        clean_path = target.split(":", 1)[1].strip("/") if ":" in target else ""
        if not clean_path:
            with self.lock:
                self.cloud_folder_url = "https://drive.google.com/drive/my-drive"
                self.cloud_folder_target = target
            return "root"

        with self.lock:
            if self.cloud_folder_url and self.cloud_folder_target == target:
                cached_id = _extract_drive_folder_id(self.cloud_folder_url)
                if cached_id:
                    return cached_id

        cur_id = "root"
        walked_ok = True
        for seg in clean_path.split("/"):
            if not seg:
                continue
            q = (
                f"'{_escape_drive_query(cur_id)}' in parents and "
                f"name = '{_escape_drive_query(seg)}' and "
                "mimeType = 'application/vnd.google-apps.folder' and trashed = false"
            )
            url = "https://www.googleapis.com/drive/v3/files?" + urlencode({
                "q": q,
                "pageSize": "10",
                "fields": "files(id,name)",
            })
            data = _coerce_json_response(
                self._drive_api_request(remote_name, rclone_bin, url, timeout=25)
            )
            files = data.get("files") if isinstance(data, dict) else None
            if not isinstance(files, list) or not files or not files[0].get("id"):
                walked_ok = False
                break
            cur_id = str(files[0]["id"]).strip()

        if walked_ok and cur_id and cur_id != "root":
            with self.lock:
                self.cloud_folder_url = f"https://drive.google.com/drive/folders/{cur_id}"
                self.cloud_folder_target = target
            return cur_id

        if _allow_rclone_fallback and rclone_bin:
            resolved_url = self._resolve_root_folder_url(rclone_bin, target, force=False)
            fid = _extract_drive_folder_id(resolved_url)
            if fid:
                return fid
        return ""

    def _reconcile_cloud_index_drive(
        self,
        remote_name: str,
        rclone_bin: str,
        target: str,
        output_root: Path,
        user: str | None = None,
        *,
        expected_files_by_user: dict[str, set[str]] | None = None,
        progress_cb=None,
    ) -> tuple[list[dict], int]:
        root_id = self._resolve_drive_root_folder_id(remote_name, rclone_bin, target)
        if not root_id:
            raise RuntimeError(f"无法定位 Google Drive 目录: {target}")

        def _list_folder(folder_id: str, extra_filter: str, fields: str) -> list[dict]:
            items: list[dict] = []
            page_token = ""
            while True:
                params = {
                    "q": f"'{_escape_drive_query(folder_id)}' in parents and {extra_filter} and trashed = false",
                    "pageSize": "1000",
                    "fields": fields,
                }
                if page_token:
                    params["pageToken"] = page_token
                url = "https://www.googleapis.com/drive/v3/files?" + urlencode(params)
                data = _coerce_json_response(
                    self._drive_api_request(remote_name, rclone_bin, url, timeout=30)
                )
                if not isinstance(data, dict):
                    break
                for row in data.get("files") or []:
                    if isinstance(row, dict):
                        items.append(row)
                page_token = str(data.get("nextPageToken") or "").strip()
                if not page_token:
                    break
            return items

        clean_user = user.lstrip("@") if user else None
        file_fields = (
            "nextPageToken,files(id,name,mimeType,size,createdTime,modifiedTime,"
            "parents,webViewLink,thumbnailLink,videoMediaMetadata)"
        )
        found_user_folders: dict[str, str] = {}
        found_at_users: set[str] = set()
        found_plain_users: set[str] = set()
        user_folders: list[tuple[str, str, str, bool]] = []
        subfolders_queried = False

        def _scan_subfolders(wanted_lower: set[str] | None) -> list[tuple[str, str, str, bool]]:
            nonlocal subfolders_queried
            subfolders_queried = True
            matched: list[tuple[str, str, str, bool]] = []
            subfolders = _list_folder(
                root_id,
                "mimeType = 'application/vnd.google-apps.folder'",
                "nextPageToken,files(id,name)",
            )
            for folder in subfolders:
                fname = str(folder.get("name") or "").strip()
                fid = str(folder.get("id") or "").strip()
                if not fname or not fid:
                    continue
                uname, is_at = _parse_drive_user_folder_name(fname)
                if not uname:
                    continue
                ukey = uname.lower()
                folder_url = f"https://drive.google.com/drive/folders/{fid}"
                if is_at:
                    found_at_users.add(ukey)
                    found_user_folders[ukey] = folder_url
                else:
                    found_plain_users.add(ukey)
                    found_user_folders.setdefault(ukey, folder_url)
                if wanted_lower is None or ukey in wanted_lower:
                    matched.append((uname, fid, fname, is_at))
            return matched

        def _list_folder_for_names(folder_id: str, wanted_names: set[str] | None) -> list[dict]:
            if wanted_names is None:
                return _list_folder(
                    folder_id,
                    "mimeType != 'application/vnd.google-apps.folder'",
                    file_fields,
                )
            if not wanted_names:
                return []
            if len(wanted_names) <= DRIVE_NAME_QUERY_BATCH * 3:
                items: list[dict] = []
                names_list = sorted(wanted_names)
                for idx in range(0, len(names_list), DRIVE_NAME_QUERY_BATCH):
                    batch = names_list[idx:idx + DRIVE_NAME_QUERY_BATCH]
                    or_clause = " or ".join(f"name = '{_escape_drive_query(n)}'" for n in batch)
                    extra = f"mimeType != 'application/vnd.google-apps.folder' and ({or_clause})"
                    items.extend(_list_folder(folder_id, extra, file_fields))
                return items
            all_items = _list_folder(
                folder_id,
                "mimeType != 'application/vnd.google-apps.folder'",
                file_fields,
            )
            return [it for it in all_items if str(it.get("name") or "").strip() in wanted_names]

        expected_by_lower: dict[str, set[str]] = {}
        wanted_root_names: set[str] | None = None
        if expected_files_by_user is not None:
            for k, names in expected_files_by_user.items():
                if not names:
                    continue
                if k:
                    expected_by_lower.setdefault(k.lstrip("@").lower(), set()).update(names)
                else:
                    wanted_root_names = set(names)
            if wanted_root_names is None:
                wanted_root_names = set()

            with self.lock:
                cached_urls = dict(self.cloud_user_folders)
                cached_at_users = set(getattr(self, "_cloud_at_user_folders", set()))
            missing_users: set[str] = set()
            for u_key in sorted(expected_by_lower):
                cached_fid = _extract_drive_folder_id(cached_urls.get(u_key))
                if cached_fid:
                    display_user = next(
                        (k.lstrip("@") for k in expected_files_by_user if k and k.lstrip("@").lower() == u_key),
                        u_key,
                    )
                    is_at = u_key in cached_at_users
                    folder_label = f"@{display_user}" if is_at else display_user
                    user_folders.append((display_user, cached_fid, folder_label, is_at))
                else:
                    missing_users.add(u_key)
            if missing_users:
                user_folders = _scan_subfolders(set(expected_by_lower))
        else:
            wanted = {clean_user.lower()} if clean_user else None
            user_folders = _scan_subfolders(wanted)

        entries: list[dict] = []

        def _append_drive_item(
            item: dict,
            item_user: str,
            parent_fid: str,
            is_root_flat: bool,
            rel_dir: str = "",
        ) -> None:
            file_id = str(item.get("id") or "").strip()
            name = str(item.get("name") or "").strip()
            if not file_id or not name:
                return
            mime_type = str(item.get("mimeType") or "").strip()
            try:
                size_val = int(item.get("size") or 0)
            except (TypeError, ValueError):
                size_val = 0
            cloud_created_at = self._parse_rclone_modtime(item.get("createdTime"))
            cloud_modified_at = self._parse_rclone_modtime(item.get("modifiedTime"))
            downloaded_at = cloud_created_at or cloud_modified_at
            vmeta = (
                item.get("videoMediaMetadata")
                if isinstance(item.get("videoMediaMetadata"), dict)
                else {}
            )
            try:
                duration_ms = int(vmeta.get("durationMillis") or 0)
            except (TypeError, ValueError):
                duration_ms = 0
            parents = item.get("parents") if isinstance(item.get("parents"), list) else []
            cloud_folder_id = str(parents[0] if parents else parent_fid or "").strip()
            cloud_thumb_url = str(item.get("thumbnailLink") or "").strip()
            cloud_url = str(item.get("webViewLink") or "").strip() or (
                f"https://drive.google.com/file/d/{file_id}/view"
            )
            local_path = (
                str(output_root / item_user / name)
                if item_user
                else str(output_root / name)
            )
            local_exists = (
                (bool(item_user) and (output_root / item_user / name).is_file())
                or (output_root / name).is_file()
            )
            remote_subdir = rel_dir or item_user
            cloud_remote = (
                f"{target.rstrip('/')}/{name}"
                if is_root_flat or not item_user
                else f"{target.rstrip('/')}/{remote_subdir}/{name}"
            )
            entries.append({
                "username": item_user,
                "filename": name,
                "cloudFileId": file_id,
                "cloudUrl": cloud_url,
                "cloudRemote": cloud_remote,
                "localDeleted": not local_exists,
                "size": size_val,
                "downloadedAt": downloaded_at,
                "cloudCreatedAt": cloud_created_at,
                "cloudModifiedAt": cloud_modified_at,
                "durationMs": duration_ms,
                "mimeType": mime_type,
                "cloudFolderId": cloud_folder_id,
                "cloudThumbUrl": cloud_thumb_url,
                "localPath": local_path,
            })

        def _fetch_user_folder(
            spec: tuple[str, str, str, bool],
        ) -> tuple[str, str, list[tuple[dict, str, str]]]:
            uname, fid, folder_label, is_at = spec
            wanted_names = expected_by_lower.get(uname.lower()) if expected_files_by_user is not None else None
            results: list[tuple[dict, str, str]] = [
                (it, fid, folder_label)
                for it in _list_folder_for_names(fid, wanted_names)
            ]
            if is_at:
                month_subfolders = _list_folder(
                    fid,
                    "mimeType = 'application/vnd.google-apps.folder'",
                    "nextPageToken,files(id,name)",
                )
                for mf in month_subfolders:
                    mname = str(mf.get("name") or "").strip()
                    mfid = str(mf.get("id") or "").strip()
                    if mname and mfid and MONTH_FOLDER_RE.fullmatch(mname):
                        rel_dir = f"{folder_label}/{mname}"
                        for it in _list_folder_for_names(mfid, wanted_names):
                            results.append((it, mfid, rel_dir))
            return uname, fid, results

        fetched_folders: list[tuple[str, str, list[tuple[dict, str, str]]]] = []
        total_folders = len(user_folders)
        if progress_cb is not None and total_folders > 0:
            try:
                progress_cb(0, total_folders, "")
            except Exception:
                pass
        if len(user_folders) > 1:
            done_folders = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(user_folders))) as pool:
                future_map = {pool.submit(_fetch_user_folder, spec): spec for spec in user_folders}
                for fut in concurrent.futures.as_completed(future_map):
                    res = fut.result()
                    fetched_folders.append(res)
                    done_folders += 1
                    if progress_cb is not None:
                        try:
                            progress_cb(done_folders, total_folders, res[0])
                        except Exception:
                            pass
        elif user_folders:
            res = _fetch_user_folder(user_folders[0])
            fetched_folders = [res]
            if progress_cb is not None:
                try:
                    progress_cb(1, total_folders, res[0])
                except Exception:
                    pass

        # Heal stale cached folder IDs if an expected upload folder returned nothing
        if expected_files_by_user is not None and not subfolders_queried:
            stale_users = {
                uname.lower()
                for uname, _, items in fetched_folders
                if not items and expected_by_lower.get(uname.lower())
            }
            if stale_users:
                refreshed = _scan_subfolders(set(expected_by_lower))
                refreshed_by_user: dict[str, list[tuple[str, str, str, bool]]] = {}
                for spec in refreshed:
                    refreshed_by_user.setdefault(spec[0].lower(), []).append(spec)
                repaired: list[tuple[str, str, list[tuple[dict, str, str]]]] = []
                for uname, old_fid, items in fetched_folders:
                    ukey = uname.lower()
                    new_specs = refreshed_by_user.get(ukey) or []
                    if ukey in stale_users and new_specs:
                        for spec in new_specs:
                            if spec[1] != old_fid or spec[3]:
                                repaired.append(_fetch_user_folder(spec))
                            else:
                                repaired.append((uname, old_fid, items))
                    else:
                        repaired.append((uname, old_fid, items))
                fetched_folders = repaired

        for uname, _, folder_items in fetched_folders:
            for item, parent_fid, rel_dir in folder_items:
                _append_drive_item(item, uname, parent_fid, is_root_flat=False, rel_dir=rel_dir)

        # Direct files in root folder (flat layout)
        if wanted_root_names is None or wanted_root_names:
            root_files = _list_folder_for_names(root_id, wanted_root_names)
            for item in root_files:
                name = str(item.get("name") or "").strip()
                if not name:
                    continue
                item_user = ""
                parsed_name = xdl.parse_media_name(name)
                if parsed_name:
                    item_user = parsed_name["user"]
                elif clean_user and name.lower().startswith(f"{clean_user.lower()}_"):
                    item_user = clean_user
                if clean_user and item_user.lower() != clean_user.lower():
                    continue
                _append_drive_item(item, item_user, root_id, is_root_flat=True)

        if found_user_folders:
            with self.lock:
                if clean_user:
                    ukey = clean_user.lower()
                    if ukey in found_user_folders:
                        self.cloud_user_folders[ukey] = found_user_folders[ukey]
                        if ukey in found_at_users:
                            self._cloud_at_user_folders.add(ukey)
                        elif ukey in found_plain_users:
                            self._cloud_at_user_folders.discard(ukey)
                else:
                    self.cloud_user_folders.update(found_user_folders)
                    self._cloud_at_user_folders.update(found_at_users)
                    self._cloud_at_user_folders.difference_update(found_plain_users - found_at_users)

        self._fetch_drive_quota(remote_name, rclone_bin)
        updated = xdl.mark_media_cloud_synced(entries) if entries else 0
        return entries, updated

    def _reconcile_cloud_index(
        self,
        rclone_bin: str,
        target: str,
        output_root: Path,
        user: str | None = None,
        remote_dest: str | None = None,
        *,
        expected_files_by_user: dict[str, set[str]] | None = None,
        progress_cb=None,
    ) -> tuple[list[dict], int]:
        scan_target = remote_dest or target
        remote_name = scan_target.split(":", 1)[0]

        is_drive = self._is_gdrive_remote(remote_name)
        if not is_drive and not RCLONE_CONFIG_FILE.is_file():
            # Allow mocked token tests without an on-disk rclone.conf
            is_drive = bool(self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False))

        if is_drive:
            token = self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False)
            if token:
                try:
                    return self._reconcile_cloud_index_drive(
                        remote_name,
                        rclone_bin,
                        target,
                        output_root,
                        user=user,
                        expected_files_by_user=expected_files_by_user,
                        progress_cb=progress_cb,
                    )
                except Exception as exc:
                    self.add_log(
                        "warn",
                        f"[cloud-sync] Drive API v3 核对失败，回退至 rclone lsjson: {exc}",
                        user=user,
                    )

        entries: list[dict] = []
        found_user_folders: dict[str, str] = {}
        if not rclone_bin:
            return entries, 0
        lsjson = subprocess.run(
            [
                rclone_bin, "lsjson",
                "--config", str(RCLONE_CONFIG_FILE),
                "-R", "--fast-list", "--no-mimetype",
                scan_target,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        if lsjson.returncode == 0 and lsjson.stdout.strip():
            items = json.loads(lsjson.stdout)
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    name = str(entry.get("Name") or "").strip()
                    rel_path = str(entry.get("Path") or name).strip()
                    file_id = str(entry.get("ID") or "").strip()
                    if entry.get("IsDir"):
                        if not user and "/" not in rel_path and name and file_id:
                            cname, _ = _parse_drive_user_folder_name(name)
                            if cname:
                                found_user_folders[cname.lower()] = (
                                    f"https://drive.google.com/drive/folders/{file_id}"
                                )
                        continue
                    if not name:
                        continue
                    cloud_url = f"https://drive.google.com/file/d/{file_id}/view" if file_id else ""
                    item_user = user.lstrip("@") if user else ""
                    if not item_user and "/" in rel_path:
                        candidate = rel_path.split("/", 1)[0]
                        cname, _ = _parse_drive_user_folder_name(candidate)
                        if cname:
                            item_user = cname
                    if not item_user:
                        parsed_name = xdl.parse_media_name(name)
                        if parsed_name:
                            item_user = parsed_name["user"]
                    local_path = (
                        str(output_root / item_user / name)
                        if item_user
                        else str(output_root / name)
                    )
                    local_exists = (
                        (bool(item_user) and (output_root / item_user / name).is_file())
                        or (output_root / name).is_file()
                    )
                    entries.append({
                        "username": item_user,
                        "filename": name,
                        "cloudFileId": file_id,
                        "cloudUrl": cloud_url,
                        "cloudRemote": f"{scan_target.rstrip('/')}/{rel_path}",
                        "localDeleted": not local_exists,
                        "size": int(entry.get("Size") or 0),
                        "downloadedAt": self._parse_rclone_modtime(entry.get("ModTime")),
                        "localPath": local_path,
                    })
        if found_user_folders:
            with self.lock:
                self.cloud_user_folders.update(found_user_folders)
        updated = xdl.mark_media_cloud_synced(entries) if entries else 0
        return entries, updated

    def refresh_cloud_index(
        self,
        user: str | None = None,
        *,
        _lock_held: bool = False,
    ) -> dict:
        if not _lock_held:
            if not self.cloud_sync_lock.acquire(blocking=False):
                return {"ok": False, "busy": True, "error": "云盘同步正在进行中，请稍候"}

        self.cloud_syncing = True
        self._cloud_sync_cancel_event.clear()
        self.mark_dirty()
        try:
            with self.lock:
                target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
                flat = self.settings.get("layout") == "flat"
                output_root = Path(self.settings["output"]).resolve()

            self._reset_cloud_progress(
                mode="refresh",
                phase="reconciling",
                phase_label="正在连接 Google Drive 核对云端索引…",
                target=target,
                scope=f"@{user}" if user else "全部目录",
            )

            remote_name = target.split(":", 1)[0]
            rclone_bin = shutil.which("rclone") or ""
            rc = self.probe_rclone(force=True)
            has_token = bool(self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False))
            if remote_name not in rc.get("remotes", []) and not has_token:
                err = f"Google Drive 远端 '{remote_name}' 尚未授权"
                with self.lock:
                    self.cloud_last_sync = {
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "status": "unconfigured",
                        "summary": err,
                        "files": 0,
                        "error": err,
                    }
                self.add_log("warn", f"[cloud-sync] {err}", user=user)
                return {"ok": False, "unconfigured": True, "error": err}

            def _on_reconcile_progress(done_cnt: int, total_cnt: int, label: str) -> None:
                pct = round(min(100.0, (done_cnt / total_cnt) * 100.0), 1) if total_cnt > 0 else 0.0
                self._update_cloud_progress(
                    phase="reconciling",
                    phaseLabel=f"核对云端目录 {done_cnt}/{total_cnt}" + (f" · @{label}" if label else ""),
                    reconcileDone=done_cnt,
                    reconcileTotal=total_cnt,
                    percent=pct,
                )

            remote_dest = f"{target.rstrip('/')}/{user}" if (user and not flat) else None
            entries, updated = self._reconcile_cloud_index(
                rclone_bin,
                target,
                output_root,
                user=user,
                remote_dest=remote_dest,
                progress_cb=_on_reconcile_progress,
            )
            quota = self._fetch_drive_quota(remote_name, rclone_bin) if self.cloud_quota is None else self.cloud_quota
            try:
                summary = xdl.media_summary()
            except Exception:
                summary = {
                    "media": self.store_summary.get("media", 0),
                    "tweets": self.store_summary.get("tweets", 0),
                    "bytes": self.store_summary.get("bytes", 0),
                }
            with self.lock:
                self.store_summary.update({
                    "media": summary["media"],
                    "tweets": summary["tweets"],
                    "bytes": summary["bytes"],
                    "users": max(self.store_summary.get("users", 0), len(self.cloud_user_folders)),
                })
                self._refresh_item_counts_locked()
                self.cloud_last_sync = {
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "status": "ok",
                    "summary": f"已刷新云盘索引 · 核对 {len(entries)} 个文件（更新 {updated} 条档案）",
                    "files": len(entries),
                    "updated": updated,
                    "error": None,
                }
                self.add_log("ok", f"[cloud-sync] {self.cloud_last_sync['summary']}", user=user)
                self.mark_dirty()
            return {
                "ok": True,
                "files": len(entries),
                "updated": updated,
                "quota": quota,
                "folderUrl": self.cloud_folder_url,
            }
        except Exception as exc:
            err = str(exc)
            with self.lock:
                self.cloud_last_sync = {
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "status": "error",
                    "summary": f"刷新云盘失败：{err}",
                    "files": 0,
                    "error": err,
                }
            self.add_log("error", f"[cloud-sync] 刷新云盘失败：{err}", user=user)
            return {"ok": False, "error": err}
        finally:
            self.cloud_syncing = False
            with self.lock:
                self.cloud_sync_progress = self._idle_cloud_progress()
            self.mark_dirty()
            self.cloud_sync_lock.release()

    @staticmethod
    def _pending_local_stats(output_root: Path, exclude_users: set[str], flat: bool) -> tuple[int, int]:
        """Return (file_count, total_bytes) for pending local media outside active download dirs."""
        count = 0
        total = 0
        if not output_root.is_dir():
            return 0, 0
        excluded_lower = {u.lower() for u in exclude_users if u}
        try:
            for path in output_root.rglob("*"):
                if not path.is_file() or path.suffix.lower() in {".part", ".tmp"}:
                    continue
                if excluded_lower:
                    if flat:
                        if any(path.name.lower().startswith(f"{ex}_") for ex in excluded_lower):
                            continue
                    else:
                        rel_parts = path.relative_to(output_root).parts
                        if rel_parts and rel_parts[0].lower() in excluded_lower:
                            continue
                count += 1
                try:
                    total += path.stat().st_size
                except OSError:
                    continue
        except OSError:
            pass
        return count, total

    @classmethod
    def _pending_local_bytes(cls, output_root: Path, exclude_users: set[str], flat: bool) -> int:
        """Sum pending local media bytes outside currently active download directories."""
        return cls._pending_local_stats(output_root, exclude_users, flat)[1]

    def _should_flush_mid_round_locked(self) -> bool:
        """Return True when pending local volume or low free disk warrant an early pipeline sync."""
        output_root = Path(self.settings["output"]).resolve()
        delete_local = bool(self.settings.get("cloudSyncDeleteLocal", True))
        if delete_local:
            info = self._get_disk_usage_info()
            if info.get("available") and (
                info.get("lowSpace")
                or info.get("freeBytes", 0) < (info.get("reserveBytes", 0) + STAGE_SYNC_WARNING_HEADROOM_BYTES)
            ):
                return True
        active_users = {it["user"] for it in self.queue if it.get("status") == "active"}
        flat = self.settings.get("layout") == "flat"
        pending_count, pending_bytes = self._pending_local_stats(output_root, active_users, flat)
        return (
            pending_bytes >= CLOUD_BATCH_BYTES_THRESHOLD
            or pending_count >= CLOUD_BATCH_FILES_THRESHOLD
        )

    def _trigger_disk_pressure_sync_locked(self, *, force: bool = False) -> None:
        """Trigger immediate stage-sync under disk pressure to upload completed files and free space."""
        if not self.settings.get("cloudSyncEnabled"):
            return
        if self.cloud_syncing or self._stage_sync_dispatch_active or self._cloud_dispatch_active:
            return
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_disk_sync_trigger_mono) < 15.0:
            return
        output_root = Path(self.settings["output"]).resolve()
        flat = self.settings.get("layout") == "flat"
        has_stageable = bool(self.collect_stageable_files(output_root, flat=flat, min_age_sec=1.0))
        if not has_stageable and not self._pending_cloud_users:
            return
        self._last_disk_sync_trigger_mono = now_mono
        self._dispatch_stage_sync_locked(min_age_sec=1.0 if force else STAGE_FILE_MIN_AGE_SEC, trigger="disk_pressure")

    def _dispatch_stage_sync_locked(self, *, min_age_sec: float = STAGE_FILE_MIN_AGE_SEC, trigger: str = "stage") -> None:
        """Start background stage-sync of completed files even while accounts remain active."""
        if self._stage_sync_dispatch_active or self.cloud_syncing:
            return
        self._stage_sync_dispatch_active = True

        def _worker() -> None:
            try:
                self.stage_sync_completed_files(trigger=trigger, min_age_sec=min_age_sec)
            except Exception:
                traceback.print_exc()
            finally:
                with self.lock:
                    self._stage_sync_dispatch_active = False

        threading.Thread(target=_worker, daemon=True).start()

    @staticmethod
    def collect_stageable_files(
        output_root: Path,
        *,
        flat: bool,
        min_age_sec: float = STAGE_FILE_MIN_AGE_SEC,
        users: set[str] | None = None,
        now: float | None = None,
    ) -> list[dict]:
        """Collect completed, stable local media files safe for live stage-sync.

        Strictly excludes .part/.tmp files, files with a sibling .part/.tmp,
        zero-byte files, recently modified files (< min_age_sec), and files whose
        size or mtime changes during inspection.
        """
        if not output_root.is_dir():
            return []
        now_ts = time.time() if now is None else float(now)
        users_lower = {u.lstrip("@").lower() for u in users if u} if users else None
        results: list[dict] = []
        try:
            candidates = list(output_root.rglob("*"))
        except OSError:
            return []
        for path in candidates:
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                fname = path.name
                low_name = fname.lower()
                if fname.startswith("."):
                    continue
                if path.suffix.lower() in {".part", ".tmp"} or low_name.endswith((".part", ".tmp")):
                    continue
                if (path.parent / f"{fname}.part").exists() or (path.parent / f"{fname}.tmp").exists():
                    continue
                rel_parts = path.relative_to(output_root).parts
                if flat:
                    parsed_p = xdl.parse_media_name(fname)
                    u_key = parsed_p["user"] if parsed_p else ""
                else:
                    u_key = rel_parts[0] if len(rel_parts) >= 2 and USER_RE.fullmatch(rel_parts[0]) else ""
                if users_lower is not None and u_key.lower() not in users_lower:
                    continue
                st1 = path.stat()
                if st1.st_size <= 0:
                    continue
                if min_age_sec > 0 and (now_ts - st1.st_mtime) < min_age_sec:
                    continue
                st2 = path.stat()
                if (st2.st_size, st2.st_mtime_ns) != (st1.st_size, st1.st_mtime_ns):
                    continue
                rel_root = path.relative_to(output_root).as_posix()
                results.append({
                    "path": path,
                    "user": u_key,
                    "filename": fname,
                    "relSrc": rel_root,
                    "relRoot": rel_root,
                    "size": int(st2.st_size),
                    "mtimeNs": int(st2.st_mtime_ns),
                })
            except (OSError, ValueError):
                continue
        return results

    def _dispatch_pending_cloud_sync_locked(self) -> None:
        """Start the background batch cloud-sync worker if not already active."""
        if self._cloud_dispatch_active or self.cloud_syncing or not self._pending_cloud_users:
            return
        self._cloud_dispatch_active = True
        threading.Thread(
            target=self._run_pending_cloud_sync_loop,
            daemon=True,
        ).start()

    def _enqueue_auto_cloud_sync(self, user: str) -> None:
        """Coalesce auto cloud syncs across multi-account rounds while protecting disk space."""
        with self.lock:
            if not self.settings.get("cloudSyncEnabled"):
                return
            clean_user = user.lstrip("@")
            if clean_user:
                self._pending_cloud_users.add(clean_user)
            if self.cloud_syncing or self._cloud_dispatch_active:
                return
            has_more_work = any(
                it.get("status") in {"active", "waiting"} for it in self.queue
            )
            if not has_more_work:
                self._dispatch_pending_cloud_sync_locked()
                return
            if self._should_flush_mid_round_locked():
                self.add_log(
                    "info",
                    "[cloud-sync] 本地待传文件较多或磁盘空间偏紧，提前执行阶段性合并同步",
                )
                self._dispatch_pending_cloud_sync_locked()

    def _run_pending_cloud_sync_loop(self) -> None:
        """Drain accumulated pending auto-sync users in batched rclone runs."""
        try:
            while not self.stop.is_set():
                with self.lock:
                    if not self.settings.get("cloudSyncEnabled") or not self._pending_cloud_users:
                        self._cloud_dispatch_active = False
                        return
                    pending = sorted(self._pending_cloud_users)
                    self._pending_cloud_users.clear()
                    active_users = sorted(
                        it["user"] for it in self.queue if it.get("status") == "active"
                    )
                    active_lower = {u.lower() for u in active_users}
                    flat = self.settings.get("layout") == "flat"
                    output_root = Path(self.settings["output"]).resolve()

                sync_user: str | None = None
                if len(pending) == 1:
                    only_user = pending[0]
                    if flat:
                        sync_user = only_user if not active_users else None
                    else:
                        other_pending_dirs = False
                        if output_root.is_dir():
                            try:
                                for child in output_root.iterdir():
                                    if (
                                        child.is_dir()
                                        and child.name.lower() != only_user.lower()
                                        and child.name.lower() not in active_lower
                                        and USER_RE.fullmatch(child.name)
                                        and count_files(child) > 0
                                    ):
                                        other_pending_dirs = True
                                        break
                            except OSError:
                                pass
                        if not other_pending_dirs:
                            sync_user = only_user

                self.sync_to_cloud(
                    user=sync_user,
                    trigger="auto",
                    exclude_users=active_users if sync_user is None else None,
                )

                with self.lock:
                    if not self._pending_cloud_users:
                        self._cloud_dispatch_active = False
                        return
                    has_more = any(
                        it.get("status") in {"active", "waiting"} for it in self.queue
                    )
                    if has_more and not self._should_flush_mid_round_locked():
                        self._cloud_dispatch_active = False
                        return
        finally:
            with self.lock:
                self._cloud_dispatch_active = False

    def _build_rclone_env(self) -> dict[str, str] | None:
        """Return subprocess env with proxy variables when proxy is active for rclone."""
        proxy, _ = _resolve_proxy_from_settings(self.settings)
        if not proxy:
            return None
        env = os.environ.copy()
        for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            env[key] = proxy
        return env

    @staticmethod
    def _parse_rclone_log_line(raw_line: str) -> dict:
        """Parse one rclone --use-json-log or plain-text log line into a structured event."""
        cleaned = clean_line(raw_line)
        if not cleaned:
            return {"kind": "empty", "msg": ""}
        if cleaned.startswith("{"):
            try:
                obj = json.loads(cleaned)
            except Exception:
                obj = None
            if isinstance(obj, dict):
                level = str(obj.get("level") or "info").strip().lower()
                msg = str(obj.get("msg") or "").strip()
                obj_name = str(obj.get("object") or "").strip()
                try:
                    size_val = int(obj.get("size") or 0)
                except (TypeError, ValueError):
                    size_val = 0
                stats = obj.get("stats")
                if isinstance(stats, dict):
                    return {"kind": "stats", "stats": stats, "msg": msg, "level": level}
                if obj_name and level in {"info", "notice"} and any(
                    tok in msg for tok in ("Copied", "Moved", "Deleted", "Unchanged skipping")
                ):
                    return {"kind": "file_ok", "object": obj_name, "msg": msg, "size": size_val}
                if level in {"error", "critical"}:
                    return {"kind": "error", "object": obj_name, "msg": msg or cleaned, "level": level}
                if level == "warning" or "ratelimit" in msg.lower() or "pacer" in msg.lower():
                    return {"kind": "warn", "object": obj_name, "msg": msg}
                return {"kind": "info", "object": obj_name, "msg": msg}

        m_ok = re.match(r"^(?:INFO|NOTICE)\s*:\s*([^:\n]+?):\s*(Copied.*|Moved.*|Deleted.*|Unchanged skipping.*)$", cleaned)
        if m_ok:
            return {"kind": "file_ok", "object": m_ok.group(1).strip(), "msg": m_ok.group(2).strip(), "size": 0}
        m_err = re.match(r"^(?:ERROR|CRITICAL)\s*:\s*(?:([^:\n]+?):\s*)?(.+)$", cleaned)
        if m_err:
            prefix = (m_err.group(1) or "").strip()
            msg = (m_err.group(2) or cleaned).strip()
            if prefix and ("/" in prefix or "\\" in prefix or "." in prefix):
                return {"kind": "error", "object": prefix, "msg": msg, "level": "error"}
            return {"kind": "error", "object": "", "msg": cleaned, "level": "error"}
        lower = cleaned.lower()
        return {
            "kind": "text",
            "msg": cleaned,
            "level": "error" if ("error" in lower or "failed" in lower) else "info",
        }

    def _record_cloud_sync_failures_locked(self, failed_items: list[dict], target: str) -> None:
        """Upsert per-file cloud sync failures under self.lock."""
        if not failed_items:
            return
        by_key: dict[tuple[str, str], dict] = {
            (str(it.get("user") or "").lower(), str(it.get("filename") or "")): it
            for it in self.cloud_sync_failures
        }
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        for item in failed_items:
            uname = str(item.get("user") or "").strip()
            fname = str(item.get("filename") or "").strip()
            if not fname:
                continue
            err_msg = str(item.get("error") or "同步失败").strip()[:360]
            reason, reason_label = _classify_cloud_sync_error(err_msg)
            key = (uname.lower(), fname)
            existing = by_key.get(key)
            if existing is not None:
                existing["tries"] = int(existing.get("tries") or 0) + 1
                existing["error"] = err_msg
                existing["reason"] = reason
                existing["reasonLabel"] = reason_label
                existing["failedAt"] = now_str
                existing["target"] = target
                existing["relPath"] = item.get("relPath") or existing.get("relPath") or fname
                existing["localPath"] = item.get("localPath") or existing.get("localPath") or ""
                existing["localExists"] = bool(item.get("localExists", True))
                if item.get("size"):
                    existing["size"] = int(item["size"])
            else:
                rec = {
                    "id": self.next_cloud_failure_id,
                    "user": uname,
                    "filename": fname,
                    "relPath": item.get("relPath") or fname,
                    "localPath": item.get("localPath") or "",
                    "localExists": bool(item.get("localExists", True)),
                    "size": int(item.get("size") or 0),
                    "reason": reason,
                    "reasonLabel": reason_label,
                    "error": err_msg,
                    "tries": 1,
                    "failedAt": now_str,
                    "target": target,
                }
                self.next_cloud_failure_id += 1
                self.cloud_sync_failures.insert(0, rec)
                by_key[key] = rec
        if len(self.cloud_sync_failures) > CLOUD_SYNC_FAILURES_MAX:
            self.cloud_sync_failures = self.cloud_sync_failures[:CLOUD_SYNC_FAILURES_MAX]

    def _resolve_cloud_sync_failures_locked(self, resolved_keys: set[tuple[str, str]]) -> int:
        """Remove failure records that have now been confirmed uploaded/reconciled."""
        if not resolved_keys or not self.cloud_sync_failures:
            return 0
        resolved_names = {fname for _, fname in resolved_keys}
        before = len(self.cloud_sync_failures)
        kept: list[dict] = []
        for entry in self.cloud_sync_failures:
            u_low = str(entry.get("user") or "").lower()
            fname = str(entry.get("filename") or "")
            if (u_low, fname) in resolved_keys or (not u_low and fname in resolved_names):
                continue
            kept.append(entry)
        self.cloud_sync_failures = kept
        return before - len(kept)

    def clear_cloud_sync_failures(self, ids: list[int] | None = None, clear_all: bool = False) -> dict:
        """Dismiss selected or all cloud sync failure records."""
        with self.lock:
            before = len(self.cloud_sync_failures)
            if clear_all or not ids:
                self.cloud_sync_failures = []
            else:
                wanted = {int(i) for i in ids if str(i).isdigit()}
                self.cloud_sync_failures = [
                    entry for entry in self.cloud_sync_failures
                    if int(entry.get("id") or 0) not in wanted
                ]
            removed = before - len(self.cloud_sync_failures)
            remaining = len(self.cloud_sync_failures)
            if removed > 0:
                self.add_log("info", f"[cloud-sync] 已清理 {removed} 条云盘失败记录")
                self.mark_dirty()
        return {"ok": True, "removed": removed, "remaining": remaining}

    def cancel_cloud_sync(self) -> dict:
        """Request cancellation of the currently running cloud sync operation."""
        with self.lock:
            if not self.cloud_syncing:
                return {"ok": False, "error": "当前没有进行中的云盘同步"}
            self._cloud_sync_cancel_event.set()
            proc = self._cloud_sync_proc
            self.cloud_sync_progress["phaseLabel"] = "正在停止同步…"
        if proc is not None:
            poll_fn = getattr(proc, "poll", None)
            term_fn = getattr(proc, "terminate", None)
            try:
                if (poll_fn is None or poll_fn() is None) and callable(term_fn):
                    term_fn()
            except OSError:
                pass
        self.add_log("warn", "[cloud-sync] 已请求停止当前 Google Drive 同步任务")
        return {"ok": True, "cancelled": True}

    def _build_rclone_sync_cmd(
        self,
        rclone_bin: str,
        action: str,
        local_src: Path,
        remote_dest: str,
        target: str,
        *,
        flat: bool,
        delete_local: bool,
        user_filter: str | None,
        is_drive: bool,
        drive_root_folder_id: str = "",
        exclude_users: list[str] | None = None,
        profile: str | None = None,
        include_users: list[str] | None = None,
        files_from: Path | None = None,
        no_traverse: bool = False,
        ram_mb: int | None = None,
    ) -> tuple[list[str], bool]:
        """Build an rclone copy/move command with speed tuning, OOM guardrails, and JSON stats."""
        remote_name = target.split(":", 1)[0]
        target_clean = target.rstrip("/")
        dest_clean = remote_dest.rstrip("/")
        effective_dest = remote_dest
        used_root_override = False

        if is_drive and drive_root_folder_id and drive_root_folder_id != "root":
            if dest_clean == target_clean:
                effective_dest = f"{remote_name}:"
                used_root_override = True
            elif dest_clean.startswith(target_clean + "/"):
                rel_dest = dest_clean[len(target_clean) + 1:].lstrip("/")
                effective_dest = f"{remote_name}:{rel_dest}"
                used_root_override = True

        active_profile = profile if profile is not None else self.settings.get("cloudSyncProfile")
        tuning = _resolve_cloud_sync_tuning(active_profile, ram_mb=ram_mb)
        clean_includes = [
            str(u or "").strip().lstrip("@")
            for u in (include_users or ())
            if str(u or "").strip().lstrip("@")
        ]
        skip_fast_list = (
            no_traverse
            or files_from is not None
            or (bool(clean_includes) and not flat and len(clean_includes) <= 8)
        )

        cmd = [
            rclone_bin,
            action,
            str(local_src),
            effective_dest,
            "--config", str(RCLONE_CONFIG_FILE),
        ]
        if used_root_override:
            cmd.extend(["--drive-root-folder-id", drive_root_folder_id])
        if not skip_fast_list:
            cmd.append("--fast-list")
        if no_traverse:
            cmd.append("--no-traverse")
        cmd.extend([
            "--transfers", str(tuning["transfers"]),
            "--checkers", str(tuning["checkers"]),
            "--buffer-size", tuning["buffer_size"],
            "--order-by", "size,mixed,50",
        ])
        if is_drive:
            cmd.extend([
                "--drive-chunk-size", tuning["drive_chunk_size"],
                "--drive-pacer-min-sleep", tuning["pacer_min_sleep"],
                "--drive-pacer-burst", str(tuning["pacer_burst"]),
            ])

        if files_from is not None:
            cmd.extend(["--files-from-raw", str(files_from)])
        elif user_filter:
            cmd.extend([
                "--filter", "- *.part",
                "--filter", "- *.tmp",
                "--filter", f"+ {user_filter}",
                "--filter", "- *",
            ])
        elif clean_includes and not flat:
            cmd.extend(["--filter", "- *.part", "--filter", "- *.tmp"])
            for inc_user in clean_includes:
                cmd.extend(["--filter", f"+ /{inc_user}/**"])
            cmd.extend(["--filter", "- *"])
        else:
            cmd.extend(["--exclude", "*.part", "--exclude", "*.tmp"])
            for ex_user in exclude_users or ():
                clean_ex = str(ex_user or "").strip().lstrip("@")
                if not clean_ex:
                    continue
                if flat:
                    cmd.extend(["--exclude", f"{clean_ex}_*"])
                else:
                    cmd.extend(["--exclude", f"{clean_ex}/**", "--exclude", f"{clean_ex}/"])

        if delete_local and not user_filter and files_from is None:
            cmd.append("--delete-empty-src-dirs")
        if delete_local:
            cmd.append("--checksum")
        cmd.extend(["--use-json-log", "--stats=1s", "-v"])
        return cmd, used_root_override

    def sync_to_cloud(
        self,
        user: str | None = None,
        trigger: str = "auto",
        exclude_users: list[str] | None = None,
        *,
        _lock_held: bool = False,
        retry_files: list[Path] | None = None,
    ) -> dict:
        if not _lock_held:
            if trigger == "manual":
                if not self.cloud_sync_lock.acquire(blocking=False):
                    return {"ok": False, "busy": True, "error": "云盘同步正在进行中，请稍候"}
            else:
                self.cloud_sync_lock.acquire()

        self.cloud_syncing = True
        self._cloud_sync_cancel_event.clear()
        sync_started_at = time.time()
        mode_name = "retry" if retry_files is not None else "sync"
        scope_label = f"@{user}" if user else ("失败重试" if retry_files is not None else "自动合并同步")
        if not _lock_held or not self.cloud_sync_progress.get("active"):
            self._reset_cloud_progress(
                mode=mode_name,
                phase="scanning",
                phase_label="正在扫描待同步媒体…",
                target=sanitize_cloud_target(self.settings.get("cloudSyncTarget")),
                scope=scope_label,
            )
        self.mark_dirty()
        files_from_tmp: Path | None = None
        try:
            rclone_bin = shutil.which("rclone")
            if not rclone_bin:
                err = "服务器未安装 rclone，无法执行云盘同步"
                with self.lock:
                    self.cloud_last_sync = {
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "status": "error",
                        "summary": err,
                        "files": 0,
                        "error": err,
                    }
                self.add_log("error", f"[cloud-sync] {err}", user=user)
                return {"ok": False, "error": err}

            need_probe = (
                not self._rclone_info.get("configured")
                or self._rclone_conf_mtime() != self._rclone_conf_mtime_ns
            )
            rc = self.probe_rclone(force=need_probe)
            with self.lock:
                target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
                delete_local = bool(self.settings.get("cloudSyncDeleteLocal", True))
                flat = self.settings.get("layout") == "flat"
                output_root = Path(self.settings["output"]).resolve()
                active_queue_users = [
                    it["user"] for it in self.queue if it.get("status") == "active"
                ]

            if exclude_users is None and user is None and retry_files is None:
                exclude_users = active_queue_users
            excluded_list = sorted({u.lstrip("@") for u in (exclude_users or []) if u})
            excluded_lower = {u.lower() for u in excluded_list}
            if retry_files is None:
                if user is None:
                    with self.lock:
                        self._pending_cloud_users = {
                            u for u in self._pending_cloud_users if u.lower() in excluded_lower
                        }
                else:
                    with self.lock:
                        self._pending_cloud_users.discard(user.lstrip("@"))

            remote_name = target.split(":", 1)[0]
            if remote_name not in rc["remotes"]:
                err = f"Google Drive 远端 '{remote_name}' 尚未授权，请先运行 bash /opt/X_Download/setup_gdrive.sh"
                with self.lock:
                    self.cloud_last_sync = {
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "status": "unconfigured",
                        "summary": err,
                        "files": 0,
                        "error": err,
                    }
                self.add_log("warn", f"[cloud-sync] {err}", user=user)
                return {"ok": False, "unconfigured": True, "error": err}

            if retry_files is not None:
                local_src = output_root
                remote_dest = target.rstrip("/")
                user_filter = None
                pending_files = [Path(p) for p in retry_files if Path(p).is_file()]
            else:
                if user and not flat:
                    local_src = output_root / user
                    remote_dest = f"{target.rstrip('/')}/{user}"
                    user_filter = None
                else:
                    local_src = output_root
                    remote_dest = target.rstrip("/")
                    user_filter = f"{user}_*" if (user and flat) else None

                pending_files = []
                if local_src.is_dir():
                    if user_filter:
                        pending_files = [
                            p for p in local_src.iterdir()
                            if is_user_media_file(p, user, flat=True)
                        ]
                    else:
                        for p in local_src.rglob("*"):
                            if not p.is_file() or p.suffix.lower() in {".part", ".tmp"}:
                                continue
                            if user is None and excluded_lower:
                                if flat:
                                    if any(p.name.lower().startswith(f"{ex}_") for ex in excluded_lower):
                                        continue
                                else:
                                    rel_parts = p.relative_to(output_root).parts
                                    if rel_parts and rel_parts[0].lower() in excluded_lower:
                                        continue
                            pending_files.append(p)

            if not pending_files:
                if trigger != "manual":
                    return {"ok": True, "synced": 0, "message": "本地暂无待同步文件"}
                self._update_cloud_progress(
                    phase="reconciling",
                    phaseLabel="本地无待传文件，正在核对 Google Drive 云端索引…",
                    target=target,
                )
                folder_url = ""
                try:
                    folder_url = self._resolve_root_folder_url(rclone_bin, target, force=False)
                except Exception as exc:
                    self.add_log("warn", f"[cloud-sync] 解析云端目录 ID 失败: {exc}", user=user)
                entries: list[dict] = []
                updated = 0
                try:
                    entries, updated = self._reconcile_cloud_index(
                        rclone_bin,
                        target,
                        output_root,
                        user=user,
                        remote_dest=remote_dest,
                        progress_cb=lambda d, t, lbl: self._update_cloud_progress(
                            phase="reconciling",
                            phaseLabel=f"核对云端目录 {d}/{t}" + (f" · @{lbl}" if lbl else ""),
                            reconcileDone=d,
                            reconcileTotal=t,
                            percent=round(min(100.0, (d / t) * 100.0), 1) if t > 0 else 0.0,
                        ),
                    )
                except Exception as exc:
                    self.add_log("warn", f"[cloud-sync] 核对云端文件失败: {exc}", user=user)
                summary = xdl.media_summary()
                with self.lock:
                    self.store_summary.update({
                        "media": summary["media"],
                        "tweets": summary["tweets"],
                        "bytes": summary["bytes"],
                    })
                    self._refresh_item_counts_locked()
                    self.cloud_last_sync = {
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "status": "ok",
                        "summary": f"本地无待传文件 · 云端已核对 {len(entries)} 个文件（更新 {updated} 条档案）",
                        "files": len(entries),
                        "updated": updated,
                        "failed": 0,
                        "error": None,
                    }
                    self.add_log(
                        "info",
                        f"[cloud-sync] {self.cloud_last_sync['summary']}",
                        user=user,
                    )
                    self.mark_dirty()
                return {
                    "ok": True,
                    "synced": len(entries),
                    "updated": updated,
                    "folderUrl": folder_url or self.cloud_folder_url,
                    "target": remote_dest,
                }

            files_by_user: dict[str, list[Path]] = {}
            file_records: list[dict] = []
            total_bytes = 0
            for p in pending_files:
                if user and not flat and retry_files is None:
                    u_key = user
                elif flat:
                    parsed_p = xdl.parse_media_name(p.name, user)
                    u_key = parsed_p["user"] if parsed_p else (user or "")
                else:
                    try:
                        rel_parts = p.relative_to(output_root).parts
                        u_key = (
                            rel_parts[0]
                            if len(rel_parts) >= 2 and USER_RE.fullmatch(rel_parts[0])
                            else ""
                        )
                    except ValueError:
                        u_key = user or ""
                try:
                    rel_src = p.relative_to(local_src).as_posix()
                except ValueError:
                    rel_src = p.name
                try:
                    rel_root = p.relative_to(output_root).as_posix()
                except ValueError:
                    rel_root = rel_src
                try:
                    fsize = int(p.stat().st_size)
                except OSError:
                    fsize = 0
                total_bytes += fsize
                files_by_user.setdefault(u_key, []).append(p)
                file_records.append({
                    "path": p,
                    "user": u_key,
                    "filename": p.name,
                    "relSrc": rel_src,
                    "relRoot": rel_root,
                    "size": fsize,
                })

            total_files = len(file_records)
            self._update_cloud_progress(
                phase="thumbs",
                phaseLabel=f"准备同步 {total_files} 个文件（共 {human_size(total_bytes)}）…",
                target=target,
                totalFiles=total_files,
                totalBytes=total_bytes,
                doneFiles=0,
                bytes=0,
                percent=0.0,
            )

            try:
                if flat:
                    xdl.backfill_directory(output_root, user)
                else:
                    for u_key in files_by_user:
                        if u_key:
                            xdl.backfill_directory(output_root / u_key, u_key)
            except Exception:
                pass

            try:
                disk_now = self._get_disk_usage_info()
                if not disk_now.get("lowSpace"):
                    thumb_ready = 0
                    for u_key, u_paths in files_by_user.items():
                        if self._cloud_sync_cancel_event.is_set():
                            break
                        thumb_ready += xdl.ensure_thumbs_for_paths(
                            u_paths,
                            username=u_key or None,
                            progress_cb=lambda done_t, total_t, fname_t: self._update_cloud_progress(
                                phase="thumbs",
                                phaseLabel=f"预处理缩略图 {done_t}/{total_t}" + (f" · {fname_t}" if fname_t else ""),
                                thumbsDone=done_t,
                                thumbsTotal=total_t,
                            ),
                        )
                    if thumb_ready:
                        self.add_log("info", f"[thumbs] 已就绪 {thumb_ready} 个待同步媒体本地微缩略图", user=user)
            except Exception as exc:
                self.add_log("warn", f"[thumbs] 同步前生成微缩略图异常: {exc}", user=user)

            if self._cloud_sync_cancel_event.is_set():
                with self.lock:
                    self.cloud_last_sync = {
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "status": "cancelled",
                        "summary": "已取消 Google Drive 同步",
                        "files": 0,
                        "failed": 0,
                        "error": None,
                    }
                return {"ok": False, "cancelled": True, "error": "同步已取消"}

            remote_meta = self._get_rclone_remote_meta(remote_name)
            is_drive = remote_meta["is_drive"]
            if not is_drive and not RCLONE_CONFIG_FILE.is_file():
                is_drive = bool(self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False))

            drive_root_override = ""
            if is_drive and not remote_meta["root_folder_id"] and ":" in target and target.split(":", 1)[1].strip("/"):
                with self.lock:
                    if self.cloud_folder_url and self.cloud_folder_target == target:
                        drive_root_override = _extract_drive_folder_id(self.cloud_folder_url)
                if not drive_root_override:
                    try:
                        drive_root_override = self._resolve_drive_root_folder_id(
                            remote_name, rclone_bin, target, _allow_rclone_fallback=False
                        )
                    except Exception:
                        drive_root_override = ""

            include_users: list[str] | None = None
            no_traverse = False
            if retry_files is not None:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding="utf-8",
                    prefix="xdl_retry_",
                    suffix=".txt",
                    delete=False,
                ) as tf:
                    tf.write("\n".join(rec["relSrc"] for rec in file_records) + "\n")
                    files_from_tmp = Path(tf.name)
                no_traverse = total_files <= 30
            elif user is None and not flat:
                named_users = sorted({rec["user"] for rec in file_records if rec["user"]})
                has_unnamed = any(not rec["user"] for rec in file_records)
                if named_users and not has_unnamed and len(named_users) <= 8:
                    include_users = named_users

            action = "move" if delete_local else "copy"
            user_count = len([u for u in files_by_user if u])
            scope_hint = (
                f"（失败重试 {total_files} 个）"
                if retry_files is not None
                else (f"（合并 {user_count} 个账号）" if user is None and user_count > 1 else "")
            )
            self.add_log(
                "info",
                f"[cloud-sync] 开始将 {total_files} 个文件（{human_size(total_bytes)}）上传至 {remote_dest}{scope_hint}（{'上传后释放本地' if delete_local else '保留本地副本'}）",
                user=user,
            )
            self._update_cloud_progress(
                phase="uploading",
                phaseLabel=f"正在上传至 Google Drive (0/{total_files})",
                totalFiles=total_files,
                totalBytes=total_bytes,
            )

            rclone_env = self._build_rclone_env()
            succeeded_relpaths: set[str] = set()
            per_file_errors: dict[str, str] = {}
            general_errors: list[str] = []
            rate_limit_hits = 0
            recent_completed: list[dict] = []

            def _norm_rel(raw_obj: str) -> str:
                return str(raw_obj or "").replace("\\", "/").strip().lstrip("/")

            def _run_rclone_once(root_override_id: str) -> tuple[int, list[str], bool]:
                nonlocal rate_limit_hits
                succeeded_relpaths.clear()
                per_file_errors.clear()
                general_errors.clear()
                last_stats_log_mono = 0.0

                cmd, used_override = self._build_rclone_sync_cmd(
                    rclone_bin,
                    action,
                    local_src,
                    remote_dest,
                    target,
                    flat=flat,
                    delete_local=delete_local,
                    user_filter=user_filter,
                    is_drive=is_drive,
                    drive_root_folder_id=root_override_id,
                    exclude_users=excluded_list if user is None else None,
                    include_users=include_users,
                    files_from=files_from_tmp,
                    no_traverse=no_traverse,
                )
                captured_lines: list[str] = []
                popen_kwargs: dict = {
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "bufsize": 1,
                }
                if rclone_env is not None:
                    popen_kwargs["env"] = rclone_env
                proc = subprocess.Popen(cmd, **popen_kwargs)
                with self.lock:
                    self._cloud_sync_proc = proc
                try:
                    if proc.stdout:
                        for line in proc.stdout:
                            cleaned = clean_line(line)
                            if not cleaned:
                                continue
                            captured_lines.append(cleaned)
                            if len(captured_lines) > 200:
                                captured_lines = captured_lines[-120:]
                            ev = self._parse_rclone_log_line(cleaned)
                            kind = ev.get("kind")
                            if kind == "stats":
                                st = ev["stats"]
                                cur_bytes = int(st.get("bytes") or 0)
                                st_total_bytes = max(total_bytes, int(st.get("totalBytes") or 0))
                                speed_bps = float(st.get("speed") or 0.0)
                                eta_val = st.get("eta")
                                eta_sec = int(eta_val) if isinstance(eta_val, (int, float)) and eta_val >= 0 else None
                                tr_done = int(st.get("transfers") or 0)
                                tr_total = max(total_files, int(st.get("totalTransfers") or 0))
                                pct = (
                                    round(min(100.0, (cur_bytes / st_total_bytes) * 100.0), 1)
                                    if st_total_bytes > 0
                                    else (round(min(100.0, (tr_done / tr_total) * 100.0), 1) if tr_total > 0 else 0.0)
                                )
                                active_list: list[dict] = []
                                for item in (st.get("transferring") or [])[:8]:
                                    if not isinstance(item, dict):
                                        continue
                                    t_name = str(item.get("name") or "").strip()
                                    if not t_name:
                                        continue
                                    t_size = int(item.get("size") or 0)
                                    t_bytes = int(item.get("bytes") or 0)
                                    t_pct = float(item.get("percentage") or (round((t_bytes / t_size) * 100.0, 1) if t_size > 0 else 0.0))
                                    active_list.append({
                                        "name": Path(t_name).name,
                                        "relPath": _norm_rel(t_name),
                                        "bytes": t_bytes,
                                        "size": t_size,
                                        "percent": round(min(100.0, max(0.0, t_pct)), 1),
                                        "speedBps": float(item.get("speedAvg") or item.get("speed") or 0.0),
                                        "etaSec": int(item["eta"]) if isinstance(item.get("eta"), (int, float)) and item["eta"] >= 0 else None,
                                    })
                                self._update_cloud_progress(
                                    phase="uploading",
                                    phaseLabel=f"上传中 {tr_done}/{tr_total} · {pct}%",
                                    doneFiles=tr_done,
                                    totalFiles=tr_total,
                                    bytes=cur_bytes,
                                    totalBytes=st_total_bytes,
                                    percent=pct,
                                    speedBps=speed_bps,
                                    etaSec=eta_sec,
                                    failedFiles=len(per_file_errors),
                                    rateLimitHits=rate_limit_hits,
                                    activeTransfers=active_list,
                                    recentCompleted=list(recent_completed),
                                )
                                now_mono = time.monotonic()
                                if now_mono - last_stats_log_mono >= 10.0:
                                    last_stats_log_mono = now_mono
                                    spd_str = f"{human_size(int(speed_bps))}/s" if speed_bps > 0 else "—"
                                    self.add_log(
                                        "info",
                                        f"[cloud-sync] 进度 {pct}% · {tr_done}/{tr_total} 文件 · {human_size(cur_bytes)}/{human_size(st_total_bytes)} · {spd_str}",
                                        user=user,
                                    )
                            elif kind == "file_ok":
                                rel_obj = _norm_rel(ev.get("object") or "")
                                if rel_obj:
                                    succeeded_relpaths.add(rel_obj)
                                    per_file_errors.pop(rel_obj, None)
                                    per_file_errors.pop(Path(rel_obj).name, None)
                                    recent_completed.append({
                                        "name": Path(rel_obj).name,
                                        "relPath": rel_obj,
                                        "size": int(ev.get("size") or 0),
                                    })
                                    if len(recent_completed) > 6:
                                        del recent_completed[:-6]
                                self.add_log("ok", f"[cloud-sync] ✓ {rel_obj or ev.get('msg')}", user=user)
                            elif kind == "error":
                                msg = str(ev.get("msg") or cleaned)
                                rel_obj = _norm_rel(ev.get("object") or "")
                                reason_code, _ = _classify_cloud_sync_error(msg)
                                if reason_code == "rate_limit":
                                    rate_limit_hits += 1
                                if rel_obj:
                                    per_file_errors[rel_obj] = msg
                                else:
                                    general_errors.append(msg)
                                self._update_cloud_progress(
                                    failedFiles=len(per_file_errors),
                                    rateLimitHits=rate_limit_hits,
                                )
                                self.add_log(
                                    "error",
                                    f"[cloud-sync] {rel_obj + ': ' if rel_obj else ''}{msg}",
                                    user=user,
                                )
                            elif kind == "warn":
                                msg = str(ev.get("msg") or cleaned)
                                if _classify_cloud_sync_error(msg)[0] == "rate_limit":
                                    rate_limit_hits += 1
                                    self._update_cloud_progress(rateLimitHits=rate_limit_hits)
                                self.add_log("warn", f"[cloud-sync] {msg}", user=user)
                            elif kind == "info":
                                msg = str(ev.get("msg") or "")
                                if msg:
                                    self.add_log("info", f"[cloud-sync] {msg}", user=user)
                            elif kind == "text":
                                msg = str(ev.get("msg") or cleaned)
                                lvl = ev.get("level") or "info"
                                self.add_log(lvl, f"[cloud-sync] {msg}", user=user)
                    return proc.wait(), captured_lines, used_override
                finally:
                    with self.lock:
                        if self._cloud_sync_proc is proc:
                            self._cloud_sync_proc = None

            rc_code, lines, used_root_override = _run_rclone_once(drive_root_override)
            cancelled = self._cloud_sync_cancel_event.is_set()
            if rc_code != 0 and used_root_override and not cancelled:
                joined_err = "\n".join(lines).lower()
                if "not found" in joined_err or "404" in joined_err:
                    with self.lock:
                        self.cloud_folder_url = ""
                        self.cloud_folder_target = ""
                    rc_code, lines, used_root_override = _run_rclone_once("")
                    cancelled = self._cloud_sync_cancel_event.is_set()

            succeeded_records: list[dict] = []
            failed_records: list[dict] = []
            fallback_err = (
                general_errors[-1]
                if general_errors
                else (clean_line(lines[-1]) if lines else f"rclone 退出码 {rc_code}")
            )
            if fallback_err.startswith("{"):
                parsed_tail = self._parse_rclone_log_line(fallback_err)
                fallback_err = str(parsed_tail.get("msg") or f"rclone 退出码 {rc_code}")

            for rec in file_records:
                rel_src = rec["relSrc"]
                rel_root = rec["relRoot"]
                fname = rec["filename"]
                p = rec["path"]
                err_for_file = (
                    per_file_errors.get(rel_src)
                    or per_file_errors.get(rel_root)
                    or per_file_errors.get(fname)
                )
                in_succeeded = (
                    rel_src in succeeded_relpaths
                    or rel_root in succeeded_relpaths
                    or fname in succeeded_relpaths
                )
                moved_away = delete_local and not p.exists()
                if err_for_file and not moved_away and not in_succeeded:
                    failed_records.append({
                        "user": rec["user"],
                        "filename": fname,
                        "relPath": rel_root,
                        "localPath": str(p),
                        "localExists": p.is_file(),
                        "size": rec["size"],
                        "error": err_for_file,
                    })
                elif in_succeeded or moved_away or (rc_code == 0 and not err_for_file and not cancelled):
                    succeeded_records.append(rec)
                elif rc_code != 0 and not cancelled:
                    failed_records.append({
                        "user": rec["user"],
                        "filename": fname,
                        "relPath": rel_root,
                        "localPath": str(p),
                        "localExists": p.is_file(),
                        "size": rec["size"],
                        "error": err_for_file or fallback_err,
                    })

            if delete_local and not flat:
                touched_dirs = {output_root / rec["user"] for rec in succeeded_records if rec["user"]}
                for u_dir in touched_dirs:
                    if u_dir.is_dir():
                        try:
                            if not any(u_dir.iterdir()):
                                u_dir.rmdir()
                        except OSError:
                            pass

            folder_url = ""
            if used_root_override:
                with self.lock:
                    folder_url = self.cloud_folder_url
            if not folder_url and succeeded_records:
                try:
                    folder_url = self._resolve_root_folder_url(rclone_bin, target, force=False)
                except Exception as exc:
                    self.add_log("warn", f"[cloud-sync] 读取云端目录链接失败: {exc}", user=user)

            entries: list[dict] = []
            updated = 0
            if succeeded_records:
                reconcile_expected: dict[str, set[str]] = {}
                for rec in succeeded_records:
                    reconcile_expected.setdefault("" if flat else rec["user"], set()).add(rec["filename"])
                self._update_cloud_progress(
                    phase="reconciling",
                    phaseLabel=f"正在核对 {len(succeeded_records)} 个已传文件的云端直链…",
                    doneFiles=len(succeeded_records),
                    failedFiles=len(failed_records),
                    activeTransfers=[],
                )
                try:
                    entries, updated = self._reconcile_cloud_index(
                        rclone_bin,
                        target,
                        output_root,
                        user=user,
                        remote_dest=remote_dest,
                        expected_files_by_user=reconcile_expected,
                    )
                except Exception as exc:
                    self.add_log("warn", f"[cloud-sync] 读取云端文件 ID 失败: {exc}", user=user)

            uploaded_count = len(succeeded_records)
            uploaded_bytes = sum(int(rec.get("size") or 0) for rec in succeeded_records)
            duration_sec = max(0.1, time.time() - sync_started_at)
            avg_speed_bps = uploaded_bytes / duration_sec if uploaded_bytes > 0 else 0.0

            resolved_keys: set[tuple[str, str]] = {
                (str(e.get("username") or "").lower(), str(e.get("filename") or ""))
                for e in entries
                if e.get("filename")
            }
            for rec in succeeded_records:
                resolved_keys.add((str(rec["user"] or "").lower(), rec["filename"]))

            if cancelled:
                status = "cancelled"
                summary_text = f"同步已手动停止 · 已完成 {uploaded_count}/{total_files} 个文件"
                first_err = None
                log_lvl = "warn"
            elif rc_code == 0 and not failed_records:
                status = "ok"
                summary_text = (
                    f"已上传 {uploaded_count} 个文件，云端已核对 {len(entries)} 个文件"
                    + ("（本地已释放）" if delete_local else "（保留本地）")
                )
                first_err = None
                log_lvl = "ok"
            elif failed_records and uploaded_count > 0:
                status = "partial"
                summary_text = f"部分同步完成：成功 {uploaded_count} 个，失败 {len(failed_records)} 个"
                first_err = failed_records[0]["error"]
                log_lvl = "warn"
            else:
                status = "error"
                first_err = failed_records[0]["error"] if failed_records else fallback_err
                summary_text = (
                    f"同步失败（{len(failed_records)} 个文件失败）：{first_err}"
                    if failed_records
                    else f"同步失败：{first_err}"
                )
                log_lvl = "error"

            try:
                summary = xdl.media_summary()
            except Exception:
                summary = {
                    "media": self.store_summary.get("media", 0),
                    "tweets": self.store_summary.get("tweets", 0),
                    "bytes": self.store_summary.get("bytes", 0),
                }
            with self.lock:
                self._resolve_cloud_sync_failures_locked(resolved_keys)
                self._record_cloud_sync_failures_locked(failed_records, target)
                self.store_summary.update({
                    "media": summary["media"],
                    "tweets": summary["tweets"],
                    "bytes": summary["bytes"],
                })
                self._refresh_item_counts_locked()
                self.cloud_last_sync = {
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "status": status,
                    "summary": summary_text,
                    "files": len(entries),
                    "uploaded": uploaded_count,
                    "failed": len(failed_records),
                    "updated": updated,
                    "avgSpeedBps": round(avg_speed_bps, 1),
                    "durationSec": round(duration_sec, 1),
                    "rateLimitHits": rate_limit_hits,
                    "error": first_err,
                }
                self.add_log(
                    log_lvl,
                    f"[cloud-sync] {summary_text}" + (f" · 平均 {human_size(int(avg_speed_bps))}/s" if avg_speed_bps > 0 and uploaded_count > 0 else ""),
                    user=user,
                )
                self.mark_dirty()

            return {
                "ok": status == "ok",
                "partial": status == "partial",
                "cancelled": status == "cancelled",
                "synced": len(entries),
                "uploaded": uploaded_count,
                "failed": len(failed_records),
                "updated": updated,
                "avgSpeedBps": round(avg_speed_bps, 1),
                "rateLimitHits": rate_limit_hits,
                "folderUrl": folder_url or self.cloud_folder_url,
                "target": remote_dest,
                "deleteLocal": delete_local,
                "error": first_err,
            }
        finally:
            if files_from_tmp is not None:
                try:
                    files_from_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            self.cloud_syncing = False
            with self.lock:
                self._cloud_sync_proc = None
                self.cloud_sync_progress = self._idle_cloud_progress()
            self.mark_dirty()
            self.cloud_sync_lock.release()
            if self.disk_paused and not self.stop.is_set():
                self._check_disk_backpressure(force=True)
            if not self.stop.is_set():
                with self.lock:
                    if (
                        self.settings.get("cloudSyncEnabled")
                        and self._pending_cloud_users
                        and not self._cloud_dispatch_active
                    ):
                        has_more = any(
                            it.get("status") in {"active", "waiting"} for it in self.queue
                        )
                        if not has_more or self._should_flush_mid_round_locked():
                            self._dispatch_pending_cloud_sync_locked()

    def stage_sync_completed_files(
        self,
        *,
        trigger: str = "stage",
        min_age_sec: float = STAGE_FILE_MIN_AGE_SEC,
        users: set[str] | None = None,
        _lock_held: bool = False,
    ) -> dict:
        """Safely copy completed local files (including from active dirs) to cloud, verify, and optionally delete.

        Never touches .part/.tmp or unstable files, uses rclone copy + Drive reconciliation
        verification before deleting any local file, and triggers auto-resume when disk frees up.
        """
        if not _lock_held:
            if not self.cloud_sync_lock.acquire(blocking=False):
                return {"ok": False, "busy": True, "error": "云盘同步正在进行中，请稍候"}

        self.cloud_syncing = True
        self._cloud_sync_cancel_event.clear()
        sync_started_at = time.time()
        files_from_tmp: Path | None = None
        try:
            rclone_bin = shutil.which("rclone")
            if not rclone_bin:
                return {"ok": False, "error": "服务器未安装 rclone"}

            need_probe = (
                not self._rclone_info.get("configured")
                or self._rclone_conf_mtime() != self._rclone_conf_mtime_ns
            )
            rc = self.probe_rclone(force=need_probe)
            with self.lock:
                target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
                delete_local = bool(self.settings.get("cloudSyncDeleteLocal", True))
                flat = self.settings.get("layout") == "flat"
                output_root = Path(self.settings["output"]).resolve()

            remote_name = target.split(":", 1)[0]
            if remote_name not in rc.get("remotes", []):
                return {"ok": False, "unconfigured": True, "error": f"远端 '{remote_name}' 尚未授权"}

            file_records = self.collect_stageable_files(
                output_root,
                flat=flat,
                min_age_sec=min_age_sec,
                users=users,
            )
            if not file_records:
                return {"ok": True, "uploaded": 0, "verified": 0, "deleted": 0, "message": "暂无可阶段同步的已完成文件"}

            total_files = len(file_records)
            total_bytes = sum(rec["size"] for rec in file_records)
            self._reset_cloud_progress(
                mode="stage",
                phase="uploading",
                phase_label=f"阶段同步已完成文件 (0/{total_files})",
                target=target,
                scope="阶段释放同步" if trigger == "disk_pressure" else "边下边传",
            )
            self.mark_dirty()

            try:
                xdl.register_media_files([rec["path"] for rec in file_records])
            except Exception as exc:
                if not is_disk_full_error(exc):
                    self.add_log("warn", f"[cloud-sync] 阶段登记媒体档案异常: {exc}")

            disk_now = self._get_disk_usage_info()
            if not disk_now.get("lowSpace"):
                try:
                    by_user: dict[str, list[Path]] = {}
                    for rec in file_records:
                        by_user.setdefault(rec["user"], []).append(rec["path"])
                    for u_key, u_paths in by_user.items():
                        xdl.ensure_thumbs_for_paths(u_paths, username=u_key or None)
                except Exception:
                    pass

            remote_meta = self._get_rclone_remote_meta(remote_name)
            is_drive = remote_meta["is_drive"]
            if not is_drive and not RCLONE_CONFIG_FILE.is_file():
                is_drive = bool(self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False))

            drive_root_override = ""
            if is_drive and not remote_meta["root_folder_id"] and ":" in target and target.split(":", 1)[1].strip("/"):
                with self.lock:
                    if self.cloud_folder_url and self.cloud_folder_target == target:
                        drive_root_override = _extract_drive_folder_id(self.cloud_folder_url)
                if not drive_root_override:
                    try:
                        drive_root_override = self._resolve_drive_root_folder_id(
                            remote_name, rclone_bin, target, _allow_rclone_fallback=False
                        )
                    except Exception:
                        drive_root_override = ""

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                prefix="xdl_stage_",
                suffix=".txt",
                delete=False,
            ) as tf:
                tf.write("\n".join(rec["relRoot"] for rec in file_records) + "\n")
                files_from_tmp = Path(tf.name)

            remote_dest = target.rstrip("/")
            rclone_env = self._build_rclone_env()
            succeeded_relpaths: set[str] = set()
            per_file_errors: dict[str, str] = {}
            general_errors: list[str] = []

            def _norm_rel(raw_obj: str) -> str:
                return str(raw_obj or "").replace("\\", "/").strip().lstrip("/")

            def _run_copy(root_override_id: str) -> tuple[int, list[str], bool]:
                succeeded_relpaths.clear()
                per_file_errors.clear()
                general_errors.clear()
                cmd, used_override = self._build_rclone_sync_cmd(
                    rclone_bin,
                    "copy",
                    output_root,
                    remote_dest,
                    target,
                    flat=flat,
                    delete_local=delete_local,
                    user_filter=None,
                    is_drive=is_drive,
                    drive_root_folder_id=root_override_id,
                    files_from=files_from_tmp,
                    no_traverse=(total_files <= 30),
                )
                captured_lines: list[str] = []
                popen_kwargs: dict = {
                    "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "bufsize": 1,
                }
                if rclone_env is not None:
                    popen_kwargs["env"] = rclone_env
                proc = subprocess.Popen(cmd, **popen_kwargs)
                with self.lock:
                    self._cloud_sync_proc = proc
                try:
                    if proc.stdout:
                        for line in proc.stdout:
                            cleaned = clean_line(line)
                            if not cleaned:
                                continue
                            captured_lines.append(cleaned)
                            if len(captured_lines) > 200:
                                captured_lines = captured_lines[-120:]
                            ev = self._parse_rclone_log_line(cleaned)
                            kind = ev.get("kind")
                            if kind == "file_ok":
                                rel_obj = _norm_rel(ev.get("object") or "")
                                if rel_obj:
                                    succeeded_relpaths.add(rel_obj)
                                    per_file_errors.pop(rel_obj, None)
                                    per_file_errors.pop(Path(rel_obj).name, None)
                            elif kind == "error":
                                msg = str(ev.get("msg") or cleaned)
                                rel_obj = _norm_rel(ev.get("object") or "")
                                if rel_obj:
                                    per_file_errors[rel_obj] = msg
                                else:
                                    general_errors.append(msg)
                            elif kind == "stats":
                                st = ev["stats"]
                                cur_bytes = int(st.get("bytes") or 0)
                                st_total_bytes = max(total_bytes, int(st.get("totalBytes") or 0))
                                tr_done = int(st.get("transfers") or 0)
                                tr_total = max(total_files, int(st.get("totalTransfers") or 0))
                                pct = (
                                    round(min(100.0, (cur_bytes / st_total_bytes) * 100.0), 1)
                                    if st_total_bytes > 0
                                    else 0.0
                                )
                                self._update_cloud_progress(
                                    phase="uploading",
                                    phaseLabel=f"阶段同步 {tr_done}/{tr_total} · {pct}%",
                                    doneFiles=tr_done,
                                    totalFiles=tr_total,
                                    bytes=cur_bytes,
                                    totalBytes=st_total_bytes,
                                    percent=pct,
                                    speedBps=float(st.get("speed") or 0.0),
                                )
                    return proc.wait(), captured_lines, used_override
                finally:
                    with self.lock:
                        if self._cloud_sync_proc is proc:
                            self._cloud_sync_proc = None

            self.add_log(
                "info",
                f"[cloud-sync] 开始阶段性上传 {total_files} 个已完成文件（{human_size(total_bytes)}，严格跳过 .part/.tmp）",
            )
            rc_code, lines, used_root_override = _run_copy(drive_root_override)
            cancelled = self._cloud_sync_cancel_event.is_set()
            if rc_code != 0 and used_root_override and not cancelled:
                joined_err = "\n".join(lines).lower()
                if "not found" in joined_err or "404" in joined_err:
                    with self.lock:
                        self.cloud_folder_url = ""
                        self.cloud_folder_target = ""
                    rc_code, lines, used_root_override = _run_copy("")
                    cancelled = self._cloud_sync_cancel_event.is_set()

            succeeded_records: list[dict] = []
            failed_records: list[dict] = []
            fallback_err = (
                general_errors[-1]
                if general_errors
                else (clean_line(lines[-1]) if lines else f"rclone 退出码 {rc_code}")
            )
            for rec in file_records:
                rel_root = rec["relRoot"]
                fname = rec["filename"]
                p = rec["path"]
                err_for_file = per_file_errors.get(rel_root) or per_file_errors.get(fname)
                in_succeeded = rel_root in succeeded_relpaths or fname in succeeded_relpaths
                if err_for_file and not in_succeeded:
                    failed_records.append({
                        "user": rec["user"],
                        "filename": fname,
                        "relPath": rel_root,
                        "localPath": str(p),
                        "localExists": p.is_file(),
                        "size": rec["size"],
                        "error": err_for_file,
                    })
                elif in_succeeded or (rc_code == 0 and not err_for_file and not cancelled):
                    succeeded_records.append(rec)
                elif rc_code != 0 and not cancelled:
                    failed_records.append({
                        "user": rec["user"],
                        "filename": fname,
                        "relPath": rel_root,
                        "localPath": str(p),
                        "localExists": p.is_file(),
                        "size": rec["size"],
                        "error": err_for_file or fallback_err,
                    })

            entries: list[dict] = []
            updated = 0
            if succeeded_records:
                reconcile_expected: dict[str, set[str]] = {}
                for rec in succeeded_records:
                    reconcile_expected.setdefault("" if flat else rec["user"], set()).add(rec["filename"])
                self._update_cloud_progress(
                    phase="reconciling",
                    phaseLabel=f"核对 {len(succeeded_records)} 个阶段上传文件…",
                    doneFiles=len(succeeded_records),
                )
                try:
                    entries, updated = self._reconcile_cloud_index(
                        rclone_bin,
                        target,
                        output_root,
                        remote_dest=remote_dest,
                        expected_files_by_user=reconcile_expected,
                    )
                except Exception as exc:
                    self.add_log("warn", f"[cloud-sync] 阶段上传核对失败（保留本地文件不删除）: {exc}")

            verified_map: dict[tuple[str, str], dict] = {}
            verified_by_name: dict[str, dict] = {}
            for entry in entries:
                fname = str(entry.get("filename") or "").strip()
                uname = str(entry.get("username") or "").strip().lower()
                if not fname:
                    continue
                if not (entry.get("cloudFileId") or entry.get("cloudUrl") or entry.get("cloudRemote")):
                    continue
                verified_map[(uname, fname)] = entry
                verified_by_name.setdefault(fname, entry)

            verified_records: list[dict] = []
            deleted_count = 0
            freed_bytes = 0
            for rec in succeeded_records:
                ventry = verified_map.get((rec["user"].lower(), rec["filename"]))
                if ventry is None and flat and not rec["user"]:
                    ventry = verified_by_name.get(rec["filename"])
                if ventry is None:
                    continue
                vsize = int(ventry.get("size") or 0)
                if vsize > 0 and vsize != rec["size"]:
                    continue
                verified_records.append(rec)
                if delete_local:
                    p = rec["path"]
                    try:
                        if not p.is_file() or p.suffix.lower() in {".part", ".tmp"}:
                            continue
                        if (p.parent / f"{p.name}.part").exists() or (p.parent / f"{p.name}.tmp").exists():
                            continue
                        st_now = p.stat()
                        if (st_now.st_size, st_now.st_mtime_ns) != (rec["size"], rec["mtimeNs"]):
                            continue
                        p.unlink()
                        deleted_count += 1
                        freed_bytes += rec["size"]
                        try:
                            xdl.mark_media_local_deleted(
                                username=rec["user"] or None,
                                filename=rec["filename"],
                                remove_if_unsynced=False,
                            )
                        except Exception:
                            pass
                    except OSError:
                        pass

            uploaded_count = len(succeeded_records)
            verified_count = len(verified_records)
            duration_sec = max(0.1, time.time() - sync_started_at)
            resolved_keys = {
                (str(rec["user"] or "").lower(), rec["filename"])
                for rec in verified_records
            }
            try:
                summary = xdl.media_summary()
            except Exception:
                summary = {
                    "media": self.store_summary.get("media", 0),
                    "tweets": self.store_summary.get("tweets", 0),
                    "bytes": self.store_summary.get("bytes", 0),
                }
            with self.lock:
                if verified_records:
                    by_user_cnt: dict[str, int] = {}
                    for rec in verified_records:
                        if rec["user"]:
                            by_user_cnt[rec["user"].lower()] = by_user_cnt.get(rec["user"].lower(), 0) + 1
                    for item in self.queue:
                        if item.get("status") == "active":
                            cnt = by_user_cnt.get(item["user"].lower(), 0)
                            if cnt:
                                item["_stageSyncedCount"] = int(item.get("_stageSyncedCount") or 0) + cnt
                    if delete_local:
                        for u_key_low in by_user_cnt:
                            u_display = next(
                                (u for u in self._pending_cloud_users if u.lower() == u_key_low),
                                None,
                            )
                            if u_display and count_user_files(output_root, u_display, flat) == 0:
                                self._pending_cloud_users.discard(u_display)
                self._resolve_cloud_sync_failures_locked(resolved_keys)
                self._record_cloud_sync_failures_locked(failed_records, target)
                self.store_summary.update({
                    "media": summary["media"],
                    "tweets": summary["tweets"],
                    "bytes": summary["bytes"],
                })
                self._refresh_item_counts_locked()
                status = (
                    "cancelled"
                    if cancelled
                    else ("ok" if rc_code == 0 and not failed_records else ("partial" if uploaded_count > 0 else "error"))
                )
                summary_text = (
                    f"阶段同步 {uploaded_count} 个文件，云端核对确认 {verified_count} 个"
                    + (f"，已释放本地 {deleted_count} 个（{human_size(freed_bytes)}）" if delete_local else "（保留本地）")
                )
                self.cloud_last_sync = {
                    "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "status": status,
                    "summary": summary_text,
                    "files": verified_count,
                    "uploaded": uploaded_count,
                    "failed": len(failed_records),
                    "updated": updated,
                    "durationSec": round(duration_sec, 1),
                    "error": failed_records[0]["error"] if failed_records else (None if rc_code == 0 else fallback_err),
                }
                self.add_log("ok" if status == "ok" else "warn", f"[cloud-sync] {summary_text}")
                self.mark_dirty()

            return {
                "ok": status == "ok",
                "uploaded": uploaded_count,
                "verified": verified_count,
                "deleted": deleted_count,
                "freedBytes": freed_bytes,
                "failed": len(failed_records),
            }
        finally:
            if files_from_tmp is not None:
                try:
                    files_from_tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            self.cloud_syncing = False
            with self.lock:
                self._cloud_sync_proc = None
                self.cloud_sync_progress = self._idle_cloud_progress()
            self.mark_dirty()
            self.cloud_sync_lock.release()
            if self.disk_paused and not self.stop.is_set():
                self._check_disk_backpressure(force=True)

    def retry_cloud_sync_failures(
        self,
        ids: list[int] | None = None,
        *,
        _lock_held: bool = False,
    ) -> dict:
        """Retry failed cloud sync files selectively using --files-from-raw."""
        if not _lock_held:
            if not self.cloud_sync_lock.acquire(blocking=False):
                return {"ok": False, "busy": True, "error": "云盘同步正在进行中，请稍候"}

        self.cloud_syncing = True
        lock_handed_off = False
        try:
            with self.lock:
                wanted_ids = {int(i) for i in ids if str(i).isdigit()} if ids else None
                selected = [
                    dict(entry)
                    for entry in self.cloud_sync_failures
                    if wanted_ids is None or int(entry.get("id") or 0) in wanted_ids
                ]
                output_root = Path(self.settings["output"]).resolve()
                target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
                flat = self.settings.get("layout") == "flat"

            if not selected:
                return {"ok": True, "retried": 0, "message": "暂无可重试的云盘失败记录"}

            existing_paths: list[Path] = []
            missing_entries: list[dict] = []
            for entry in selected:
                uname = str(entry.get("user") or "").strip()
                fname = str(entry.get("filename") or "").strip()
                candidates = []
                if entry.get("localPath"):
                    candidates.append(Path(entry["localPath"]))
                if uname and fname and not flat:
                    candidates.append(output_root / uname / fname)
                if fname:
                    candidates.append(output_root / fname)
                found_path = next((cand for cand in candidates if cand.is_file()), None)
                if found_path is not None:
                    existing_paths.append(found_path)
                else:
                    missing_entries.append(entry)

            if missing_entries:
                rclone_bin = shutil.which("rclone") or ""
                expected_missing: dict[str, set[str]] = {}
                for entry in missing_entries:
                    u_key = "" if flat else str(entry.get("user") or "").strip()
                    expected_missing.setdefault(u_key, set()).add(str(entry.get("filename") or ""))
                found_keys: set[tuple[str, str]] = set()
                try:
                    entries, _ = self._reconcile_cloud_index(
                        rclone_bin,
                        target,
                        output_root,
                        expected_files_by_user=expected_missing,
                    )
                    found_keys = {
                        (str(e.get("username") or "").lower(), str(e.get("filename") or ""))
                        for e in entries
                        if e.get("filename")
                    }
                except Exception:
                    pass
                with self.lock:
                    if found_keys:
                        self._resolve_cloud_sync_failures_locked(found_keys)
                    for entry in missing_entries:
                        pair = (str(entry.get("user") or "").lower(), str(entry.get("filename") or ""))
                        if pair in found_keys:
                            continue
                        for cur in self.cloud_sync_failures:
                            if int(cur.get("id") or 0) == int(entry.get("id") or 0):
                                cur["localExists"] = False
                                cur["reason"] = "not_found"
                                cur["reasonLabel"] = "文件不存在"
                                cur["error"] = "本地源文件已不存在且云端未找到"
                                break
                    self.mark_dirty()

            if not existing_paths:
                return {"ok": True, "retried": 0, "message": "已完成核对，本地无待重传文件"}

            lock_handed_off = True
            return self.sync_to_cloud(
                user=None,
                trigger="manual",
                _lock_held=True,
                retry_files=existing_paths,
            )
        finally:
            if not lock_handed_off:
                self.cloud_syncing = False
                with self.lock:
                    self.cloud_sync_progress = self._idle_cloud_progress()
                self.mark_dirty()
                self.cloud_sync_lock.release()

    def _read_gdrive_access_token(
        self,
        remote_name: str,
        rclone_bin: str,
        force_refresh: bool = False,
    ) -> str | None:
        def _parse_token() -> tuple[str | None, bool]:
            if not RCLONE_CONFIG_FILE.is_file():
                return None, False
            cfg = configparser.ConfigParser(interpolation=None)
            try:
                cfg.read(str(RCLONE_CONFIG_FILE), encoding="utf-8")
            except Exception:
                return None, False
            if not cfg.has_section(remote_name):
                return None, False
            if cfg.get(remote_name, "type", fallback="").strip().lower() != "drive":
                return None, False
            raw_tok = cfg.get(remote_name, "token", fallback="").strip()
            if not raw_tok:
                return None, False
            try:
                tok = json.loads(raw_tok)
            except Exception:
                return None, False
            access = str(tok.get("access_token") or "").strip() or None
            expired = False
            exp_raw = str(tok.get("expiry") or "").strip()
            if exp_raw:
                try:
                    exp_dt = datetime.fromisoformat(exp_raw.replace("Z", "+00:00"))
                    if exp_dt.timestamp() <= time.time() + 60:
                        expired = True
                except Exception:
                    pass
            return access, expired

        access_token, is_expired = _parse_token()
        if force_refresh or not access_token or is_expired:
            if rclone_bin and RCLONE_CONFIG_FILE.is_file():
                try:
                    subprocess.run(
                        [
                            rclone_bin, "lsd", f"{remote_name}:",
                            "--config", str(RCLONE_CONFIG_FILE),
                            "--max-depth", "1",
                        ],
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    access_token, _ = _parse_token()
                except Exception:
                    pass
        return access_token

    def _fetch_drive_thumbnail_links(
        self,
        remote_name: str,
        rclone_bin: str,
        rows: list[dict],
    ) -> tuple[dict[str, str], str | None]:
        wanted_ids = {str(r.get("cloudFileId") or "").strip() for r in rows if r.get("cloudFileId")}
        if not wanted_ids:
            return {}, None

        token = self._read_gdrive_access_token(remote_name, rclone_bin, force_refresh=False)
        if not token:
            return {}, None

        def _drive_get_json(url: str) -> dict | None:
            nonlocal token
            for attempt in range(2):
                req = urllib.request.Request(
                    url,
                    headers={"Authorization": f"Bearer {token}"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        return json.loads(resp.read().decode("utf-8"))
                except urllib.error.HTTPError as exc:
                    if exc.code == 401 and attempt == 0:
                        refreshed = self._read_gdrive_access_token(
                            remote_name, rclone_bin, force_refresh=True
                        )
                        if refreshed:
                            token = refreshed
                            continue
                    return None
                except Exception:
                    return None
            return None

        folder_ids: list[str] = []
        seen_folders: set[str] = set()
        with self.lock:
            urls = list(self.cloud_user_folders.values())
            if self.cloud_folder_url:
                urls.append(self.cloud_folder_url)
        for url in urls:
            if "/folders/" not in str(url):
                continue
            fid = str(url).split("/folders/", 1)[1].split("?", 1)[0].strip("/")
            if fid and fid not in seen_folders and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", fid):
                seen_folders.add(fid)
                folder_ids.append(fid)

        links: dict[str, str] = {}
        for fid in folder_ids:
            page_token = ""
            while True:
                params = {
                    "q": f"'{fid}' in parents and trashed = false",
                    "pageSize": "1000",
                    "fields": "nextPageToken,files(id,thumbnailLink)",
                }
                if page_token:
                    params["pageToken"] = page_token
                url = "https://www.googleapis.com/drive/v3/files?" + urlencode(params)
                data = _drive_get_json(url)
                if not isinstance(data, dict):
                    break
                for item in data.get("files") or []:
                    if not isinstance(item, dict):
                        continue
                    item_id = str(item.get("id") or "").strip()
                    tlink = str(item.get("thumbnailLink") or "").strip()
                    if item_id in wanted_ids and tlink:
                        links[item_id] = tlink
                page_token = str(data.get("nextPageToken") or "").strip()
                if not page_token or len(links) >= len(wanted_ids):
                    break
            if len(links) >= len(wanted_ids):
                break

        missing_ids = [fid for fid in wanted_ids if fid not in links]
        for fid in missing_ids:
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", fid):
                continue
            url = f"https://www.googleapis.com/drive/v3/files/{quote(fid, safe='')}?fields=id,thumbnailLink"
            data = _drive_get_json(url)
            if isinstance(data, dict):
                tlink = str(data.get("thumbnailLink") or "").strip()
                if tlink:
                    links[fid] = tlink

        return links, token

    def backfill_cloud_thumbs(self, user: str | None = None) -> dict:
        if not self.thumb_backfill_lock.acquire(blocking=False):
            return {"ok": False, "busy": True, "error": "缩略图补全正在进行中，请稍候"}

        self.thumb_backfilling = True
        self.mark_dirty()
        generated = 0
        try:
            if not shutil.which("ffmpeg"):
                err = "服务器未安装 ffmpeg，无法生成微缩略图"
                self.add_log("warn", f"[thumbs] {err}", user=user)
                return {"ok": False, "error": err, "thumbs": xdl.thumbs_summary()}

            missing = xdl.list_media_missing_thumbs(username=user)
            if not missing:
                summary = xdl.thumbs_summary()
                return {"ok": True, "generated": 0, "remaining": 0, "thumbs": summary}

            with self.lock:
                target = sanitize_cloud_target(self.settings.get("cloudSyncTarget"))
                flat = self.settings.get("layout") == "flat"
                output_root = Path(self.settings["output"]).resolve()

            cloud_pending: list[dict] = []
            for row in missing:
                uname = row.get("username") or ""
                fname = row.get("filename") or ""
                candidates: list[Path] = []
                if row.get("path"):
                    candidates.append(Path(row["path"]))
                if uname and fname:
                    candidates.append(output_root / uname / fname)
                if fname:
                    candidates.append(output_root / fname)
                local_src = None
                for cand in candidates:
                    try:
                        if cand.is_file() and cand.stat().st_size > 0:
                            local_src = cand
                            break
                    except OSError:
                        continue
                if local_src is not None:
                    if xdl.generate_thumbnail(local_src, row["key"]) is not None:
                        generated += 1
                    continue
                if row.get("cloudSynced"):
                    cloud_pending.append(row)

            if cloud_pending:
                rclone_bin = shutil.which("rclone")
                rc = self.probe_rclone(force=True)
                remote_name = target.split(":", 1)[0]
                if rclone_bin and remote_name in rc.get("remotes", []):
                    # Phase 2A: Fast Drive API thumbnailLink batch fetch -> local WebP cache
                    thumb_links, access_token = self._fetch_drive_thumbnail_links(
                        remote_name, rclone_bin, cloud_pending
                    )
                    fast_rows = [
                        r for r in cloud_pending
                        if r.get("cloudFileId") and r["cloudFileId"] in thumb_links
                    ]
                    succeeded_keys: set[str] = set()
                    if fast_rows:
                        self.add_log(
                            "info",
                            f"[thumbs] 正在通过 Drive 缩略图接口快速转换 {len(fast_rows)} 个云端封面…",
                            user=user,
                        )
                        with tempfile.TemporaryDirectory(prefix="xdl_thumb_dl_") as dl_td:
                            dl_root = Path(dl_td)

                            def _fetch_fast_one(row: dict) -> str | None:
                                key = row["key"]
                                fid = row["cloudFileId"]
                                link = re.sub(r"=s\d+$", "=s480", thumb_links[fid])
                                img_bytes = None
                                hdr_sets = (
                                    [{"Authorization": f"Bearer {access_token}"}, {}]
                                    if access_token
                                    else [{}]
                                )
                                for hdrs in hdr_sets:
                                    req = urllib.request.Request(link, headers=hdrs)
                                    try:
                                        with urllib.request.urlopen(req, timeout=20) as resp:
                                            data = resp.read()
                                            if len(data) >= 64:
                                                img_bytes = data
                                                break
                                    except Exception:
                                        continue
                                if not img_bytes:
                                    return None
                                tmp_src = dl_root / f"{key}.jpg"
                                try:
                                    tmp_src.write_bytes(img_bytes)
                                    if xdl.generate_thumbnail(tmp_src, key) is not None:
                                        return key
                                finally:
                                    try:
                                        tmp_src.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                                return None

                            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                                futs = [pool.submit(_fetch_fast_one, r) for r in fast_rows]
                                for fut in concurrent.futures.as_completed(futs):
                                    try:
                                        res_key = fut.result()
                                        if res_key:
                                            succeeded_keys.add(res_key)
                                            generated += 1
                                    except Exception:
                                        pass

                    cloud_pending = [
                        r for r in cloud_pending if r["key"] not in succeeded_keys
                    ]

                # Phase 2B: Batched rclone copy fallback for any remaining cloud files
                if cloud_pending and rclone_bin and remote_name in rc.get("remotes", []):
                    target_prefix = target.rstrip("/") + "/"
                    rel_map: dict[str, dict] = {}
                    name_map: dict[str, dict] = {}
                    unique_rels: list[str] = []
                    seen_rels: set[str] = set()
                    for row in cloud_pending:
                        remote_val = str(row.get("cloudRemote") or "").strip()
                        if remote_val.startswith(target_prefix):
                            rel = remote_val[len(target_prefix):].lstrip("/")
                        elif row.get("username") and not flat:
                            rel = f"{row['username']}/{row['filename']}"
                        else:
                            rel = row["filename"]
                        if not rel:
                            continue
                        rel_map[rel] = row
                        if row.get("filename"):
                            name_map[row["filename"]] = row
                        if rel not in seen_rels:
                            seen_rels.add(rel)
                            unique_rels.append(rel)

                    if unique_rels:
                        batch_size = 15
                        self.add_log(
                            "info",
                            f"[thumbs] 回退拉取剩余 {len(unique_rels)} 个云端文件生成微缩略图…",
                            user=user,
                        )
                        for idx in range(0, len(unique_rels), batch_size):
                            batch = unique_rels[idx:idx + batch_size]
                            with tempfile.TemporaryDirectory(prefix="xdl_thumb_bf_") as td:
                                td_path = Path(td)
                                tmp_media_dir = td_path / "media"
                                tmp_media_dir.mkdir(parents=True, exist_ok=True)
                                files_from = td_path / "files.txt"
                                files_from.write_text("\n".join(batch) + "\n", encoding="utf-8")

                                try:
                                    cp_res = subprocess.run(
                                        [
                                            rclone_bin, "copy",
                                            target, str(tmp_media_dir),
                                            "--config", str(RCLONE_CONFIG_FILE),
                                            "--files-from", str(files_from),
                                            "--fast-list",
                                            "--transfers", "2",
                                        ],
                                        capture_output=True,
                                        text=True,
                                        encoding="utf-8",
                                        errors="replace",
                                        timeout=300,
                                    )
                                    if cp_res.returncode != 0:
                                        err_msg = clean_line(cp_res.stderr or cp_res.stdout or f"rclone exit {cp_res.returncode}")
                                        self.add_log("warn", f"[thumbs] 批次拉取部分文件异常: {err_msg}", user=user)
                                except Exception as exc:
                                    self.add_log("warn", f"[thumbs] 批次拉取超时或失败: {exc}", user=user)

                                work_items: list[tuple[Path, str]] = []
                                for fpath in tmp_media_dir.rglob("*"):
                                    if not fpath.is_file():
                                        continue
                                    rel_found = fpath.relative_to(tmp_media_dir).as_posix()
                                    matched = rel_map.get(rel_found) or name_map.get(fpath.name)
                                    if matched and matched.get("key"):
                                        work_items.append((fpath, matched["key"]))

                                def _build_one(item: tuple[Path, str]) -> bool:
                                    fpath, key = item
                                    try:
                                        return xdl.generate_thumbnail(fpath, key) is not None
                                    finally:
                                        try:
                                            fpath.unlink(missing_ok=True)
                                        except OSError:
                                            pass

                                if work_items:
                                    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                                        futs = [pool.submit(_build_one, it) for it in work_items]
                                        for fut in concurrent.futures.as_completed(futs):
                                            try:
                                                if fut.result():
                                                    generated += 1
                                            except Exception:
                                                pass

            remaining = len(xdl.list_media_missing_thumbs(username=user))
            summary = xdl.thumbs_summary()
            with self.lock:
                self._refresh_item_counts_locked()
            self.add_log(
                "ok" if remaining == 0 else "info",
                f"[thumbs] 已补全 {generated} 张本地微缩略图（现有 {summary['count']} 张 / {human_size(summary['bytes'])}，待补 {remaining} 个）",
                user=user,
            )
            self.mark_dirty()
            return {
                "ok": True,
                "generated": generated,
                "remaining": remaining,
                "thumbs": summary,
            }
        finally:
            self.thumb_backfilling = False
            self.mark_dirty()
            self.thumb_backfill_lock.release()


def count_user_files(output_dir: Path, user: str, flat: bool) -> int:
    if flat:
        return count_files(output_dir, user=user, flat=True)
    return count_files(output_dir / user)


class Bridge:
    def pick_folder(self):
        import webview
        window = webview.windows[0] if webview.windows else None
        if window is None:
            return None
        result = window.create_file_dialog(webview.FileDialog.FOLDER)
        return str(result[0]) if result else None

    def pick_file(self):
        import webview
        window = webview.windows[0] if webview.windows else None
        if window is None:
            return None
        result = window.create_file_dialog(
            webview.FileDialog.OPEN,
            file_types=("Cookie files (*.txt)", "All files (*.*)"),
        )
        return str(result[0]) if result else None


def _synthesize_netscape_cookies(auth_token: str, ct0: str) -> str:
    token = str(auth_token or "").strip()
    csrf = str(ct0 or "").strip()
    if not token or not csrf:
        raise ValueError("auth_token 和 ct0 均不能为空")
    for label, val in (("auth_token", token), ("ct0", csrf)):
        if len(val) > 512 or any(ch in val for ch in ("\r", "\n", "\t", " ")):
            raise ValueError(f"{label} 格式无效，请仅填入 Cookie 值本身")
        if not val.isascii() or not val.isprintable():
            raise ValueError(f"{label} 包含非法字符")
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated by XDL Web",
    ]
    for domain in (".x.com", ".twitter.com"):
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tauth_token\t{token}")
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\tct0\t{csrf}")
    return "\n".join(lines) + "\n"


class Handler(SimpleHTTPRequestHandler):
    app: AppState

    def log_message(self, fmt, *args):
        return

    def end_headers(self):
        if not self.path.startswith("/api/"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def translate_path(self, path):
        parsed = urlparse(path)
        clean = parsed.path.lstrip("/") or "index.html"
        target = (APP_DIR / clean).resolve()
        try:
            target.relative_to(APP_DIR.resolve())
        except ValueError:
            return str(APP_DIR / "index.html")
        return str(target)

    def _client_ip(self) -> str:
        peer = self.client_address[0] if self.client_address else ""
        return xdl_auth.extract_client_ip(peer, self.headers)

    def _is_https(self) -> bool:
        return xdl_auth.is_https_request(self.headers)

    def _session_token(self) -> str | None:
        cookies = xdl_auth.parse_cookies(self.headers.get("Cookie"))
        return cookies.get(xdl_auth.AUTH_COOKIE_NAME)

    def _current_session(self) -> dict | None:
        if not self.app.auth_required:
            return {"username": "local", "remember": False, "refreshed": False}
        sess = self.app.auth.validate_session(self._session_token())
        if sess and sess.get("refreshed"):
            self._pending_set_cookie = xdl_auth.build_session_cookie(
                self._session_token() or "",
                sess["ttl"],
                self._is_https(),
            )
        return sess

    def _require_auth_json(self) -> dict | None:
        sess = self._current_session()
        if sess is None:
            self._json({"ok": False, "authRequired": True, "error": "请先登录"}, 401)
            return None
        return sess

    def _shortcut_token(self, payload: dict | None = None) -> str | None:
        direct = str(self.headers.get("X-XDL-Token") or "").strip()
        if direct:
            return direct
        auth_hdr = str(self.headers.get("Authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            bearer = auth_hdr[7:].strip()
            if bearer:
                return bearer
        if isinstance(payload, dict) and isinstance(payload.get("token"), str):
            tok = payload["token"].strip()
            if tok:
                return tok
        return None

    def _require_shortcut_auth(self, payload: dict | None = None) -> dict | None:
        if not self.app.auth_required:
            return {"username": "local", "via": "local"}
        sess = self._current_session()
        if sess is not None:
            return sess
        tok_user = self.app.auth.validate_shortcut_token(self._shortcut_token(payload))
        if tok_user is not None:
            return tok_user
        self._json(
            {
                "ok": False,
                "authRequired": True,
                "status": "error",
                "title": "XDL 认证失败",
                "message": "Shortcut Token 无效或已重置，请前往 XDL 网页端复制最新 Token",
                "error": "Shortcut Token 无效或未提供",
            },
            401,
        )
        return None

    def _redirect(self, location: str, status: int = 302) -> None:
        self.send_response(status)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _json(self, payload, status=200, extra_headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        pending_cookie = getattr(self, "_pending_set_cookie", None)
        if pending_cookie and not (extra_headers and any(k.lower() == "set-cookie" for k, _ in extra_headers)):
            self.send_header("Set-Cookie", pending_cookie)
        if extra_headers:
            for key, val in extra_headers:
                self.send_header(key, val)
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > 4 * 1024 * 1024:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:
            return {}

    def _resolve_media_remote(self, row: dict | None) -> str:
        if row and row.get("cloudRemote"):
            remote_val = str(row["cloudRemote"]).strip()
            if ":" in remote_val:
                return remote_val.split(":", 1)[0].strip()
        target = sanitize_cloud_target(self.app.settings.get("cloudSyncTarget"))
        return target.split(":", 1)[0]

    def _serve_media_file(self, query: dict) -> None:
        key = unquote((query.get("key") or [""])[0]).strip()
        user = unquote((query.get("user") or [""])[0]).strip().lstrip("@")
        filename = unquote((query.get("filename") or [""])[0]).strip()
        download = (query.get("download") or ["0"])[0] == "1"

        if key and not MEDIA_KEY_RE.fullmatch(key):
            self._json({"ok": False, "error": "无效的媒体索引"}, 400)
            return
        if user and not USER_RE.fullmatch(user):
            self._json({"ok": False, "error": "无效的用户名"}, 400)
            return
        if filename and (filename != Path(filename).name or ".." in filename):
            self._json({"ok": False, "error": "无效的文件名"}, 400)
            return
        if not key and (not user or not filename):
            self._json({"ok": False, "error": "缺少媒体标识参数"}, 400)
            return

        row = None
        if key and (not user or not filename):
            try:
                row = xdl.get_media_row(key=key)
            except Exception:
                row = None

        output_root = Path(self.app.settings["output"]).resolve()
        eff_user = user or str((row or {}).get("username") or "").lstrip("@")
        eff_filename = filename or str((row or {}).get("filename") or "")
        candidates: list[Path] = []
        if row and row.get("path"):
            candidates.append(Path(row["path"]))
        if eff_user and eff_filename:
            candidates.append(output_root / eff_user / eff_filename)
        if eff_filename:
            candidates.append(output_root / eff_filename)

        target = None
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
                if resolved.is_relative_to(output_root) and resolved.is_file():
                    target = resolved
                    break
            except OSError:
                continue

        if target is not None:
            ctype, _ = mimetypes.guess_type(str(target))
            ctype = str((row or {}).get("mimeType") or "").strip() or ctype or "application/octet-stream"
            size = target.stat().st_size
            range_mode, start, end = _parse_range_header(self.headers.get("Range"), size)
            if range_mode == "invalid":
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            status = 206 if range_mode == "partial" else 200
            length = max(0, end - start + 1) if size > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            if download:
                self.send_header(
                    "Content-Disposition",
                    f"attachment; filename*=UTF-8''{quote(target.name)}",
                )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

            if length <= 0:
                return
            sent_bytes = 0
            try:
                with target.open("rb") as fh:
                    fh.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = fh.read(min(65536, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        sent_bytes += len(chunk)
                        remaining -= len(chunk)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            finally:
                if sent_bytes > 0:
                    self.app.record_stream_bytes(sent_bytes)
            return

        if row is None:
            try:
                row = xdl.get_media_row(
                    key=key or None,
                    username=user or None,
                    filename=filename or None,
                )
            except Exception:
                row = None

        cloud_file_id = str((row or {}).get("cloudFileId") or "").strip()
        if not row or not cloud_file_id:
            self._json({"ok": False, "error": "文件不存在或已移动"}, 404)
            return

        remote_name = self._resolve_media_remote(row)
        rclone_bin = shutil.which("rclone") or ""
        drive_url = f"https://www.googleapis.com/drive/v3/files/{quote(cloud_file_id, safe='')}?alt=media"
        range_header = self.headers.get("Range")
        req_headers = {"Range": range_header} if range_header else {}

        try:
            resp = self.app._drive_api_request(
                remote_name,
                rclone_bin,
                drive_url,
                method="GET",
                headers=req_headers,
                timeout=60,
                raw=True,
            )
        except urllib.error.HTTPError as exc:
            code = int(exc.code)
            cr = exc.headers.get("Content-Range") if exc.headers else None
            try:
                exc.close()
            except Exception:
                pass
            if code == 416:
                self.send_response(416)
                if cr:
                    self.send_header("Content-Range", cr)
                self.end_headers()
                return
            if code == 404:
                self._json({"ok": False, "error": "云端文件不存在或已被移除"}, 404)
                return
            self._json({"ok": False, "error": f"云端媒体读取失败 (HTTP {code})"}, 502)
            return
        except Exception as exc:
            self._json({"ok": False, "error": f"云端媒体代理失败: {exc}"}, 502)
            return

        upstream_status = getattr(resp, "status", None)
        if upstream_status is None and hasattr(resp, "getcode"):
            upstream_status = resp.getcode()
        status = 206 if upstream_status == 206 else 200
        disp_name = Path(str(row.get("filename") or eff_filename or f"{cloud_file_id}.bin")).name
        guessed_type, _ = mimetypes.guess_type(disp_name)
        upstream_headers = getattr(resp, "headers", None) or {}
        upstream_ctype = upstream_headers.get("Content-Type") if hasattr(upstream_headers, "get") else None
        ctype = str(row.get("mimeType") or "").strip() or guessed_type or upstream_ctype or "application/octet-stream"
        content_length = upstream_headers.get("Content-Length") if hasattr(upstream_headers, "get") else None
        content_range = upstream_headers.get("Content-Range") if hasattr(upstream_headers, "get") else None

        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        if content_length is not None:
            self.send_header("Content-Length", str(content_length))
        if status == 206 and content_range:
            self.send_header("Content-Range", str(content_range))
        if download:
            self.send_header(
                "Content-Disposition",
                f"attachment; filename*=UTF-8''{quote(disp_name)}",
            )
        self.send_header("Cache-Control", "private, max-age=300")
        self.end_headers()

        sent_bytes = 0
        try:
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                sent_bytes += len(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            if sent_bytes > 0:
                self.app.record_stream_bytes(sent_bytes)
            try:
                resp.close()
            except Exception:
                pass

    def _serve_media_thumb(self, query: dict) -> None:
        key = unquote((query.get("key") or [""])[0]).strip()
        if not key or not MEDIA_KEY_RE.fullmatch(key):
            self._json({"ok": False, "error": "无效的缩略图索引"}, 400)
            return

        target = xdl.thumb_path_for_key(key)
        thumbs_root = xdl.get_thumbs_dir().resolve()
        if target is not None:
            try:
                resolved = target.resolve()
                if resolved.is_relative_to(thumbs_root) and resolved.is_file():
                    data = resolved.read_bytes()
                    ctype = "image/webp" if resolved.suffix.lower() == ".webp" else "image/jpeg"
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "private, max-age=2592000, immutable")
                    pending_cookie = getattr(self, "_pending_set_cookie", None)
                    if pending_cookie:
                        self.send_header("Set-Cookie", pending_cookie)
                    self.end_headers()
                    try:
                        self.wfile.write(data)
                    except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                        return
                    return
            except OSError:
                pass

        try:
            row = xdl.get_media_row(key=key)
        except Exception:
            row = None
        if not row or (not row.get("cloudThumbUrl") and not row.get("cloudFileId")):
            self._json({"ok": False, "error": "缩略图不存在"}, 404)
            return

        remote_name = self._resolve_media_remote(row)
        rclone_bin = shutil.which("rclone") or ""
        cloud_file_id = str(row.get("cloudFileId") or "").strip()

        def _fetch_fresh_thumb_url() -> str:
            if not cloud_file_id:
                return ""
            meta_url = f"https://www.googleapis.com/drive/v3/files/{quote(cloud_file_id, safe='')}?fields=thumbnailLink"
            try:
                meta = _coerce_json_response(
                    self.app._drive_api_request(remote_name, rclone_bin, meta_url, timeout=20)
                )
            except Exception:
                return ""
            if isinstance(meta, dict):
                return _upgrade_drive_thumb_url(meta.get("thumbnailLink"))
            return ""

        def _download_thumb(url: str) -> tuple[bytes | None, str | None, int | None]:
            try:
                resp = self.app._drive_api_request(
                    remote_name, rclone_bin, url, method="GET", timeout=20, raw=True
                )
                if isinstance(resp, bytes):
                    return (resp if len(resp) >= 32 else None), None, 200
                with resp:
                    raw_data = resp.read()
                    hdrs = getattr(resp, "headers", None)
                    resp_ct = hdrs.get("Content-Type") if hdrs else None
                return (raw_data if len(raw_data) >= 32 else None), resp_ct, 200
            except urllib.error.HTTPError as exc:
                code = int(exc.code)
                try:
                    exc.close()
                except Exception:
                    pass
                return None, None, code
            except Exception:
                return None, None, None

        thumb_url = _upgrade_drive_thumb_url(row.get("cloudThumbUrl"))
        fetched_fresh = False
        if not thumb_url:
            thumb_url = _fetch_fresh_thumb_url()
            fetched_fresh = True
        if not thumb_url:
            self._json({"ok": False, "error": "缩略图不存在"}, 404)
            return

        img_bytes, resp_ctype, err_code = _download_thumb(thumb_url)
        if not img_bytes and not fetched_fresh and cloud_file_id and err_code in {401, 403, 404, 410, None}:
            fresh_url = _fetch_fresh_thumb_url()
            if fresh_url:
                img_bytes, resp_ctype, _ = _download_thumb(fresh_url)

        if not img_bytes:
            self._json({"ok": False, "error": "云端缩略图拉取失败"}, 404)
            return

        try:
            thumbs_root.mkdir(parents=True, exist_ok=True)
            dest = thumbs_root / f"{key}.jpg"
            tmp = thumbs_root / f".{key}.{os.getpid()}.{threading.get_ident()}.tmp"
            tmp.write_bytes(img_bytes)
            os.replace(tmp, dest)
        except OSError:
            pass

        ctype = str(resp_ctype or "").split(";", 1)[0].strip().lower()
        if not ctype.startswith("image/"):
            if img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
                ctype = "image/webp"
            elif img_bytes[:8] == b"\x89PNG\r\n\x1a\n":
                ctype = "image/png"
            else:
                ctype = "image/jpeg"

        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(img_bytes)))
        self.send_header("Cache-Control", "private, max-age=604800")
        pending_cookie = getattr(self, "_pending_set_cookie", None)
        if pending_cookie:
            self.send_header("Set-Cookie", pending_cookie)
        self.end_headers()
        try:
            self.wfile.write(img_bytes)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def _handle_media_trash(self, payload: dict) -> None:
        key = str(payload.get("key") or "").strip() or None
        user = str(payload.get("user") or "").strip().lstrip("@") or None
        filename = str(payload.get("filename") or "").strip() or None
        delete_local = bool(payload.get("deleteLocal", True))

        if key and not MEDIA_KEY_RE.fullmatch(key):
            self._json({"ok": False, "error": "无效的媒体索引"}, 400)
            return
        if user and not USER_RE.fullmatch(user):
            self._json({"ok": False, "error": "无效的用户名"}, 400)
            return
        if filename and (filename != Path(filename).name or ".." in filename):
            self._json({"ok": False, "error": "无效的文件名"}, 400)
            return
        if not key and (not user or not filename):
            self._json({"ok": False, "error": "缺少媒体标识参数"}, 400)
            return

        row = xdl.get_media_row(key=key, username=user, filename=filename)
        if not row:
            self._json({"ok": False, "error": "未找到对应的媒体记录"}, 404)
            return

        cloud_file_id = str(row.get("cloudFileId") or "").strip()
        if cloud_file_id:
            remote_name = self._resolve_media_remote(row)
            rclone_bin = shutil.which("rclone") or ""
            drive_url = f"https://www.googleapis.com/drive/v3/files/{quote(cloud_file_id, safe='')}"
            try:
                self.app._drive_api_request(
                    remote_name,
                    rclone_bin,
                    drive_url,
                    method="PATCH",
                    json_body={"trashed": True},
                    timeout=30,
                )
            except urllib.error.HTTPError as exc:
                code = int(exc.code)
                try:
                    exc.close()
                except Exception:
                    pass
                if code != 404:
                    self._json(
                        {"ok": False, "error": f"移入 Google Drive 回收站失败 (HTTP {code})"},
                        502,
                    )
                    return
            except Exception as exc:
                self._json(
                    {"ok": False, "error": f"移入 Google Drive 回收站失败: {exc}"},
                    502,
                )
                return

        if delete_local:
            output_root = Path(self.app.settings["output"]).resolve()
            row_user = str(row.get("username") or "").lstrip("@")
            row_fname = str(row.get("filename") or "")
            candidates: list[Path] = []
            if row.get("path"):
                candidates.append(Path(row["path"]))
            if row_user and row_fname:
                candidates.append(output_root / row_user / row_fname)
            if row_fname:
                candidates.append(output_root / row_fname)
            for candidate in candidates:
                try:
                    resolved = candidate.resolve()
                    if resolved.is_relative_to(output_root) and resolved.is_file():
                        resolved.unlink()
                except OSError:
                    continue

        xdl.delete_media_row(key=row["key"])
        summary = xdl.media_summary()
        fname_label = str(row.get("filename") or row["key"])
        with self.app.lock:
            self.app.store_summary.update({
                "media": summary["media"],
                "tweets": summary["tweets"],
                "bytes": summary["bytes"],
            })
            self.app._refresh_item_counts_locked()
            self.app.add_log(
                "info",
                f"已将 {fname_label} 移入 Google Drive 回收站",
                user=str(row.get("username") or "") or None,
            )
            self.app.mark_dirty()

        self._json({
            "ok": True,
            "trashed": True,
            "key": row["key"],
            "state": self.app.snapshot(),
        })

    def _serve_shortcut_file(self, *, head_only: bool = False) -> None:
        target = (APP_DIR / "xdl-download.shortcut").resolve()
        try:
            if not target.is_relative_to(APP_DIR.resolve()) or not target.is_file():
                if head_only:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                else:
                    self._json({"ok": False, "error": "快捷指令安装包尚未构建，请运行 scripts/build_ios_shortcut.py"}, 404)
                return
            data = target.read_bytes()
        except OSError:
            if head_only:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._json({"ok": False, "error": "无法读取快捷指令安装包"}, 500)
            return

        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header(
            "Content-Disposition",
            'attachment; filename="XDL.shortcut"; filename*=UTF-8\'\'XDL%E4%B8%8B%E8%BD%BD.shortcut',
        )
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if head_only:
            return
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def do_HEAD(self):
        parsed = urlparse(self.path)
        route = re.sub(r"/+", "/", parsed.path)
        if route == "/shortcut/XDL.shortcut":
            self._serve_shortcut_file(head_only=True)
            return
        public_routes = {
            "/login", "/login.html", "/shortcut", "/shortcut.html",
            "/shortcut/XDL.shortcut", "/styles.css", "/login.js", "/api/health",
        }
        if self.app.auth_required and route not in public_routes:
            if self._current_session() is None:
                if route in {"/", "/index.html"}:
                    self._redirect("/login")
                    return
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
        if route in {"/login", "/login.html"}:
            self.path = "/login.html"
        elif route in {"/shortcut", "/shortcut.html"}:
            self.path = "/shortcut.html"
        super().do_HEAD()

    def do_GET(self):
        parsed = urlparse(self.path)
        route = re.sub(r"/+", "/", parsed.path)
        query = parse_qs(parsed.query)

        if route == "/shortcut/XDL.shortcut":
            self._serve_shortcut_file(head_only=False)
            return
        if route in {"/shortcut", "/shortcut.html"}:
            self.path = "/shortcut.html"
            super().do_GET()
            return

        if route == "/api/health":
            if self.app.auth_required:
                self._json({
                    "ok": True,
                    "app": "xdl-web",
                    "version": "2.0",
                    "authRequired": True,
                    "configured": self.app.auth.is_configured(),
                })
            else:
                self._json({
                    "ok": True,
                    "app": "xdl-web",
                    "version": "2.0",
                    "pid": os.getpid(),
                    "url": self.app.server_url,
                    "lanUrl": self.app.lan_url,
                })
            return

        if route == "/api/auth/status":
            sess = self._current_session()
            self._json({
                "ok": True,
                "authRequired": self.app.auth_required,
                "configured": self.app.auth.is_configured(),
                "authenticated": sess is not None,
                "username": sess["username"] if sess else None,
            })
            return

        if route == "/api/shortcut/single":
            if self._require_shortcut_auth({"token": (query.get("token") or [""])[0]}) is None:
                return
            self.app.touch_activity()
            tweet_id_param = (query.get("tweet_id") or query.get("tweetId") or [""])[0].strip() or None
            url_param = (query.get("url") or query.get("tweet_url") or [""])[0].strip() or None
            try:
                result = self.app.get_single_tweet_shortcut_status(
                    tweet_id=tweet_id_param,
                    raw_url=url_param,
                )
                self._json(result)
            except ValueError as exc:
                msg = str(exc)
                self._json(
                    {
                        "ok": False,
                        "status": "error",
                        "title": "单条推文查询失败",
                        "message": msg,
                        "error": msg,
                    },
                    400,
                )
            return

        if route.startswith("/api/"):
            if self._require_auth_json() is None:
                return
        elif self.app.auth_required:
            if route in {"/login", "/login.html"}:
                if self._current_session() is not None:
                    self._redirect("/")
                    return
                self.path = "/login.html"
                super().do_GET()
                return
            if route not in {"/styles.css", "/login.js"}:
                if self._current_session() is None:
                    if route.endswith((".js", ".txt", ".json")):
                        self.send_error(401, "Authentication required")
                    else:
                        self._redirect("/login")
                    return

        if route == "/api/state":
            self._json(self.app.snapshot())
            return
        if route == "/api/nodes":
            ping_raw = (query.get("ping") or [""])[0].strip().lower()
            live_ping = ping_raw in {"1", "true", "yes"}
            self._json(self.app.get_worker_nodes_status(live_ping=live_ping))
            return
        if route == "/api/shortcut/download":
            self._serve_shortcut_file(head_only=False)
            return
        if route == "/api/shortcut/config":
            token = self.app.auth.get_shortcut_token(create=True) if self.app.auth_required else ""
            self._json({
                "ok": True,
                "authRequired": self.app.auth_required,
                "token": token or "",
                "inspectPath": "/api/shortcut/inspect",
                "submitPath": "/api/shortcut/submit",
                "singlePath": "/api/shortcut/single",
                "installPath": "/shortcut",
                "downloadPath": "/shortcut/XDL.shortcut",
                "shortcutFileReady": (APP_DIR / "xdl-download.shortcut").is_file(),
                "durationOptions": list(SHORTCUT_DURATION_OPTIONS),
            })
            return
        if route == "/api/logs":
            try:
                since = max(0, int((query.get("since") or ["0"])[0]))
            except ValueError:
                since = 0
            user = (query.get("user") or [""])[0].strip() or None
            level = (query.get("level") or ["all"])[0].strip() or "all"
            try:
                limit = max(1, min(2000, int((query.get("limit") or ["500"])[0])))
            except ValueError:
                limit = 500
            self._json(self.app.get_logs(since=since, user=user, level=level, limit=limit))
            return
        if route == "/api/media/file":
            self.app.touch_activity()
            self._serve_media_file(query)
            return
        if route == "/api/media/thumb":
            self._serve_media_thumb(query)
            return
        if route == "/api/media/zip":
            self.app.touch_activity()
            self._serve_media_zip(query)
            return
        if route == "/api/history":
            self.app.touch_activity()
            user = (query.get("user") or [""])[0].lstrip("@")
            try:
                limit = int((query.get("limit") or ["20"])[0])
            except ValueError:
                limit = 20
            limit = max(1, min(200, limit))
            try:
                summary = xdl.media_summary(user) if user else xdl.media_summary()
                history = xdl.recent_media(user, limit) if user else []
                self._json({
                    "ok": True,
                    "user": user,
                    "summary": summary,
                    "history": history,
                })
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return
        if route == "/api/folders":
            self.app.touch_activity()
            keyword = (query.get("q") or [""])[0].strip() or None
            sort_by = (query.get("sortBy") or ["updated"])[0].strip().lower()
            if sort_by not in {"updated", "name", "count", "size", "videos"}:
                sort_by = "updated"
            sort_dir = (query.get("sortDir") or ["desc"])[0].strip().lower()
            sort_dir = "asc" if sort_dir == "asc" else "desc"
            try:
                folders = xdl.list_creator_folders(
                    keyword=keyword,
                    sort_by=sort_by,
                    sort_dir=sort_dir,
                )
                with self.app.lock:
                    user_folders_map = dict(self.app.cloud_user_folders)
                    root_folder_url = self.app.cloud_folder_url
                enriched: list[dict] = []
                for folder in folders:
                    if not isinstance(folder, dict):
                        continue
                    item = dict(folder)
                    fid = str(item.get("cloudFolderId") or "").strip()
                    uname_key = str(item.get("username") or "").strip().lower()
                    if fid:
                        item["cloudFolderUrl"] = f"https://drive.google.com/drive/folders/{fid}"
                    else:
                        mapped = str(user_folders_map.get(uname_key) or "").strip()
                        if mapped and "/folders/" not in mapped and re.fullmatch(r"[A-Za-z0-9_-]{8,128}", mapped):
                            mapped = f"https://drive.google.com/drive/folders/{mapped}"
                        item["cloudFolderUrl"] = mapped
                    enriched.append(item)
                self._json({
                    "ok": True,
                    "folders": enriched,
                    "total": len(enriched),
                    "cloudFolderUrl": root_folder_url,
                })
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return
        if route == "/api/completed":
            self.app.touch_activity()
            user = (query.get("user") or [""])[0].lstrip("@") or None
            kind = (query.get("kind") or ["all"])[0]
            storage = (query.get("storage") or ["all"])[0]
            keyword = (query.get("q") or [""])[0].strip() or None
            sort_by = (query.get("sortBy") or ["created"])[0].strip().lower()
            if sort_by not in {"created", "modified", "tweet", "size", "name"}:
                sort_by = "created"
            sort_dir = (query.get("sortDir") or ["desc"])[0].strip().lower()
            sort_dir = "asc" if sort_dir == "asc" else "desc"
            date_range = (query.get("dateRange") or ["all"])[0].strip().lower()
            if date_range not in {"all", "today", "week", "month"}:
                date_range = "all"
            try:
                limit = int((query.get("limit") or ["300"])[0])
            except ValueError:
                limit = 300
            limit = max(1, min(2000, limit))
            try:
                offset = int((query.get("offset") or ["0"])[0])
            except ValueError:
                offset = 0
            offset = max(0, offset)
            kind_arg = kind if kind in {"images", "videos"} else None
            storage_arg = storage if storage in {"local", "cloud"} else None
            try:
                rows = xdl.list_media(
                    username=user,
                    limit=limit,
                    offset=offset,
                    kind=kind_arg,
                    keyword=keyword,
                    storage=storage_arg,
                    sort_by=sort_by,
                    sort_dir=sort_dir,
                    date_range=date_range,
                )
                filtered_total = int(xdl.count_media(
                    username=user,
                    kind=kind_arg,
                    keyword=keyword,
                    storage=storage_arg,
                    sort_by=sort_by,
                    date_range=date_range,
                ))
                totals = xdl.media_kind_counts()
                self._json({
                    "ok": True,
                    "rows": rows,
                    "offset": offset,
                    "hasMore": (offset + len(rows)) < filtered_total,
                    "filteredTotal": filtered_total,
                    "sortBy": sort_by,
                    "sortDir": sort_dir,
                    "dateRange": date_range,
                    "totals": totals,
                    "summary": xdl.media_summary(),
                })
            except Exception as exc:
                self._json({"ok": False, "error": str(exc)}, 500)
            return
        if route == "/api/traffic":
            self._json({"ok": True, "traffic": self.app.sample_traffic(force=True)})
            return
        if route == "/api/quit":
            if self.app.cloud_mode:
                self._json({"ok": False, "error": "云端服务模式下已禁用远程关停"}, 403)
                return
            self.app.allow_window_close = True
            self._json({"ok": True})
            threading.Thread(target=self.app.stop.set, daemon=True).start()
            return
        if route == "/api/busy":
            snapshot = self.app.snapshot()
            self._json({
                "ok": True,
                "busy": bool(snapshot.get("busy") or snapshot.get("running")),
                "activeCount": snapshot.get("activeCount", 0),
                "running": bool(snapshot.get("running")),
            })
            return
        if route in {"/", "/index.html"}:
            self.app.touch_activity()
        super().do_GET()

    def _serve_media_zip(self, query: dict) -> None:
        user = unquote((query.get("user") or [""])[0]).lstrip("@")
        if not user or not USER_RE.fullmatch(user):
            self._json({"ok": False, "error": "无效的用户名"}, 400)
            return
        output_root = Path(self.app.settings["output"]).resolve()
        files: list[Path] = []
        seen: set[Path] = set()
        user_dir = (output_root / user).resolve()
        if user_dir.is_relative_to(output_root) and user_dir.is_dir():
            for path in sorted(user_dir.rglob("*")):
                resolved = path.resolve()
                if resolved.is_relative_to(output_root) and resolved.is_file() and resolved.suffix.lower() not in {".part", ".tmp"}:
                    if resolved not in seen:
                        seen.add(resolved)
                        files.append(resolved)
        if output_root.is_dir():
            for path in sorted(output_root.iterdir()):
                if is_user_media_file(path, user, flat=True):
                    resolved = path.resolve()
                    if resolved.is_relative_to(output_root) and resolved not in seen:
                        seen.add(resolved)
                        files.append(resolved)

        if not files:
            self._json({"ok": False, "error": f"@{user} 当前没有本地媒体文件可打包（可能已转存至 Google Drive）"}, 404)
            return

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(prefix=f"xdl_{user}_", suffix=".zip", delete=False) as tf:
                tmp_path = Path(tf.name)
            with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_STORED) as zf:
                for fpath in files:
                    zf.write(fpath, arcname=fpath.name)
            size = tmp_path.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "application/zip")
            self.send_header("Content-Length", str(size))
            self.send_header(
                "Content-Disposition",
                f"attachment; filename*=UTF-8''{quote(user + '_media.zip')}",
            )
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            with tmp_path.open("rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def do_POST(self):
        route = re.sub(r"/+", "/", urlparse(self.path).path)
        payload = self._body()
        try:
            if route == "/api/auth/login":
                if not self.app.auth_required:
                    self._json({"ok": True, "authRequired": False, "username": "local"})
                    return
                result = self.app.auth.verify_login(
                    payload.get("username"),
                    payload.get("password"),
                    client_ip=self._client_ip(),
                    user_agent=self.headers.get("User-Agent", ""),
                    remember=bool(payload.get("remember")),
                )
                status = int(result.pop("status", 200 if result.get("ok") else 401))
                headers = []
                if result.get("ok"):
                    self.app.touch_activity()
                    token = result.pop("token")
                    ttl = result.pop("ttl")
                    headers.append(("Set-Cookie", xdl_auth.build_session_cookie(token, ttl, self._is_https())))
                    self.app.add_log("info", f"管理员 {result.get('username')} 已登录 ({self._client_ip()})")
                elif status == 429 and result.get("retryAfter"):
                    headers.append(("Retry-After", str(int(result["retryAfter"]))))
                self._json(result, status=status, extra_headers=headers)
                return

            if route == "/api/auth/logout":
                self.app.auth.logout_session(self._session_token())
                self._json(
                    {"ok": True, "redirect": "/login"},
                    extra_headers=[("Set-Cookie", xdl_auth.build_clear_cookie(self._is_https()))],
                )
                return

            if route in {"/api/shortcut/inspect", "/api/shortcut/submit", "/api/shortcut/single"}:
                if self._require_shortcut_auth(payload) is None:
                    return
                self.app.touch_activity()
                try:
                    if route == "/api/shortcut/inspect":
                        result = self.app.inspect_shortcut_url(payload.get("url") or "")
                        self._json(result)
                    elif route == "/api/shortcut/single":
                        status_code, result = self.app.submit_single_tweet_shortcut(payload)
                        self._json(result, status_code)
                    else:
                        result = self.app.submit_shortcut_task(payload)
                        self._json(result)
                except ValueError as exc:
                    msg = str(exc)
                    title = "单条推文链接无效" if route == "/api/shortcut/single" else "XDL 快捷指令处理失败"
                    self._json(
                        {
                            "ok": False,
                            "status": "error",
                            "title": title,
                            "message": msg,
                            "error": msg,
                        },
                        400,
                    )
                return

            sess = self._require_auth_json()
            if sess is None:
                return
            self.app.touch_activity()

            if route == "/api/auth/change-password":
                new_password = payload.get("newPassword")
                new_username = payload.get("newUsername")
                current_password = payload.get("currentPassword")
                try:
                    result = self.app.auth.change_credentials(
                        current_password=current_password,
                        new_password=new_password,
                        new_username=new_username,
                        client_ip=self._client_ip(),
                        user_agent=self.headers.get("User-Agent", ""),
                        keep_remember=bool(sess.get("remember")),
                    )
                except ValueError as exc:
                    self._json({"ok": False, "error": str(exc)}, status=400)
                    return
                status = int(result.pop("status", 200 if result.get("ok") else 400))
                headers = []
                if result.get("ok"):
                    token = result.pop("token")
                    ttl = result.pop("ttl")
                    headers.append(("Set-Cookie", xdl_auth.build_session_cookie(token, ttl, self._is_https())))
                    self.app.add_log("ok", f"管理员凭据已更新（用户名：{result.get('username')}）")
                    result["state"] = self.app.snapshot()
                self._json(result, status=status, extra_headers=headers)
                return

            if route == "/api/auth/logout-all":
                self.app.auth.logout_all()
                self.app.add_log("warn", "已注销全部已登录设备的会话")
                self._json(
                    {"ok": True, "redirect": "/login"},
                    extra_headers=[("Set-Cookie", xdl_auth.build_clear_cookie(self._is_https()))],
                )
                return

            if route == "/api/add":
                result = self.app.add_users(payload.get("users") or [])
                self._json({"ok": True, **result, "state": self.app.snapshot()})
            elif route == "/api/start":
                self.app.start()
                self._json({"ok": True, "state": self.app.snapshot()})
            elif route == "/api/pause":
                self.app.pause()
                self._json({"ok": True, "state": self.app.snapshot()})
            elif route == "/api/stop":
                result = self.app.stop_all()
                self._json({**result, "state": self.app.snapshot()})
            elif route == "/api/disk/resume":
                result = self.app.resume_from_disk_pause()
                status = 200 if result.get("ok") else 409
                self._json({**result, "state": self.app.snapshot()}, status=status)
            elif route == "/api/nodes/altare/pause":
                paused = bool(payload.get("paused"))
                result = self.app.set_altare_dispatch_paused(paused)
                self._json({**result, "state": self.app.snapshot()})
            elif route == "/api/accounts/enable":
                raw_user = str(payload.get("username") or "").strip().lstrip("@")
                if not raw_user:
                    self._json({"ok": False, "error": "username 不能为空"}, status=400)
                    return
                result = self.app.reenable_central_account(raw_user)
                status = 200 if result.get("ok") else 404
                self._json({**result, "state": self.app.snapshot()}, status=status)
            elif route == "/api/command":
                result = self.app.execute_command(payload.get("command") or "")
                status = 200 if result.get("ok") else 400
                self._json(result, status=status)
            elif route == "/api/logs/clear":
                self.app.clear_logs()
                self._json({"ok": True, "state": self.app.snapshot()})
            elif route == "/api/pick-folder":
                if self.app.cloud_mode:
                    self._json({"ok": False, "cloudMode": True, "error": "云端服务模式下使用服务器固定存储目录"})
                    return
                picked = pick_folder_dialog(self.app.settings.get("output", ""))
                self._json({"ok": True, "path": picked})
            elif route == "/api/pick-file":
                if self.app.cloud_mode:
                    self._json({"ok": False, "cloudMode": True, "error": "云端服务模式请直接上传或粘贴 Cookie"})
                    return
                picked = pick_file_dialog(self.app.settings.get("cookies", ""))
                self._json({"ok": True, "path": picked})
            elif route == "/api/upload-cookies":
                content = payload.get("content")
                auth_token = payload.get("authToken")
                ct0 = payload.get("ct0")
                if isinstance(auth_token, str) and isinstance(ct0, str) and (auth_token.strip() or ct0.strip()):
                    try:
                        content = _synthesize_netscape_cookies(auth_token, ct0)
                    except ValueError as exc:
                        self._json({"ok": False, "error": str(exc)}, 400)
                        return
                elif not isinstance(content, str) or not content.strip():
                    self._json({"ok": False, "error": "请上传 cookies.txt 或填写 auth_token 与 ct0"}, 400)
                    return
                if len(content.encode("utf-8", errors="ignore")) > 2 * 1024 * 1024:
                    self._json({"ok": False, "error": "Cookie 文件过大（上限 2 MB）"}, 400)
                    return
                xdl.XDL_HOME.mkdir(parents=True, exist_ok=True)
                target = xdl.XDL_HOME / "cookies.txt"
                target.write_text(content, encoding="utf-8")
                try:
                    os.chmod(target, 0o600)
                except OSError:
                    pass
                self.app.update_settings({
                    "cookiesSource": "file",
                    "cookies": str(target),
                })
                self.app.add_log("ok", f"已保存 Cookie 至 {target}")
                self._json({"ok": True, "path": str(target), "state": self.app.snapshot()})
            elif route == "/api/media/delete":
                user = str(payload.get("user") or "").strip().lstrip("@")
                filename = str(payload.get("filename") or "").strip()
                if not user or not USER_RE.fullmatch(user):
                    self._json({"ok": False, "error": "无效的用户名"}, 400)
                    return
                output_root = Path(self.app.settings["output"]).resolve()
                deleted_files = 0
                if filename:
                    if filename != Path(filename).name or ".." in filename:
                        self._json({"ok": False, "error": "无效的文件名"}, 400)
                        return
                    for candidate in (output_root / user / filename, output_root / filename):
                        try:
                            resolved = candidate.resolve()
                            if resolved.is_relative_to(output_root) and resolved.is_file():
                                resolved.unlink()
                                deleted_files += 1
                        except OSError:
                            pass
                    xdl.mark_media_local_deleted(username=user, filename=filename)
                else:
                    user_dir = (output_root / user).resolve()
                    if user_dir.is_relative_to(output_root) and user_dir.is_dir():
                        for path in list(user_dir.rglob("*")):
                            try:
                                resolved = path.resolve()
                                if resolved.is_relative_to(output_root) and resolved.is_file():
                                    resolved.unlink()
                                    deleted_files += 1
                            except OSError:
                                pass
                        try:
                            if not any(user_dir.iterdir()):
                                user_dir.rmdir()
                        except OSError:
                            pass
                    if output_root.is_dir():
                        for path in list(output_root.iterdir()):
                            if is_user_media_file(path, user, flat=True):
                                try:
                                    resolved = path.resolve()
                                    if resolved.is_relative_to(output_root):
                                        resolved.unlink()
                                        deleted_files += 1
                                except OSError:
                                    pass
                    xdl.mark_media_local_deleted(username=user)
                summary = xdl.media_summary()
                with self.app.lock:
                    self.app.store_summary.update({
                        "media": summary["media"],
                        "tweets": summary["tweets"],
                        "bytes": summary["bytes"],
                    })
                    self.app._refresh_item_counts_locked()
                    self.app.add_log("info", f"已清理 @{user} 本地媒体 {deleted_files} 个文件", user=user)
                    self.app.mark_dirty()
                self._json({"ok": True, "deleted": deleted_files, "state": self.app.snapshot()})
            elif route == "/api/media/trash":
                self._handle_media_trash(payload)
            elif route == "/api/cloud-sync/test":
                result = self.app.test_cloud_sync()
                status = 200 if result.get("ok") else 400
                self._json(result, status=status)
            elif route == "/api/cloud-sync/refresh":
                user = str(payload.get("user") or "").strip().lstrip("@") or None
                if user and not USER_RE.fullmatch(user):
                    self._json({"ok": False, "error": "无效的用户名"}, 400)
                    return
                if self.app.cloud_syncing or not self.app.cloud_sync_lock.acquire(blocking=False):
                    self._json({"ok": False, "busy": True, "error": "云盘同步正在进行中，请稍候"}, 409)
                    return
                self.app.cloud_syncing = True
                self.app._reset_cloud_progress(
                    mode="refresh",
                    phase="reconciling",
                    phase_label="正在连接 Google Drive 核对云端索引…",
                    target=sanitize_cloud_target(self.app.settings.get("cloudSyncTarget")),
                    scope=f"@{user}" if user else "全部目录",
                )
                self.app.mark_dirty()
                threading.Thread(
                    target=self.app.refresh_cloud_index,
                    kwargs={"user": user, "_lock_held": True},
                    daemon=True,
                ).start()
                self._json({"ok": True, "started": True, "state": self.app.snapshot()})
            elif route == "/api/cloud-sync/run":
                user = str(payload.get("user") or "").strip().lstrip("@") or None
                if user and not USER_RE.fullmatch(user):
                    self._json({"ok": False, "error": "无效的用户名"}, 400)
                    return
                if self.app.cloud_syncing or not self.app.cloud_sync_lock.acquire(blocking=False):
                    self._json({"ok": False, "busy": True, "error": "云盘同步正在进行中，请稍候"}, 409)
                    return
                self.app.cloud_syncing = True
                self.app._reset_cloud_progress(
                    mode="sync",
                    phase="scanning",
                    phase_label="正在准备 Google Drive 同步…",
                    target=sanitize_cloud_target(self.app.settings.get("cloudSyncTarget")),
                    scope=f"@{user}" if user else "手动全量同步",
                )
                self.app.mark_dirty()
                threading.Thread(
                    target=self.app.sync_to_cloud,
                    kwargs={"user": user, "trigger": "manual", "_lock_held": True},
                    daemon=True,
                ).start()
                self._json({"ok": True, "started": True, "state": self.app.snapshot()})
            elif route == "/api/cloud-sync/retry":
                raw_ids = payload.get("ids")
                ids = [int(i) for i in raw_ids if str(i).isdigit()] if isinstance(raw_ids, list) else None
                if self.app.cloud_syncing or not self.app.cloud_sync_lock.acquire(blocking=False):
                    self._json({"ok": False, "busy": True, "error": "云盘同步正在进行中，请稍候"}, 409)
                    return
                self.app.cloud_syncing = True
                self.app._reset_cloud_progress(
                    mode="retry",
                    phase="scanning",
                    phase_label="正在准备重传失败文件…",
                    target=sanitize_cloud_target(self.app.settings.get("cloudSyncTarget")),
                    scope="失败重传",
                )
                self.app.mark_dirty()
                threading.Thread(
                    target=self.app.retry_cloud_sync_failures,
                    kwargs={"ids": ids, "_lock_held": True},
                    daemon=True,
                ).start()
                self._json({"ok": True, "started": True, "state": self.app.snapshot()})
            elif route == "/api/cloud-sync/failures/clear":
                raw_ids = payload.get("ids")
                ids = [int(i) for i in raw_ids if str(i).isdigit()] if isinstance(raw_ids, list) else None
                clear_all = bool(payload.get("all"))
                res = self.app.clear_cloud_sync_failures(ids=ids, clear_all=clear_all)
                self._json({**res, "state": self.app.snapshot()})
            elif route == "/api/cloud-sync/cancel":
                res = self.app.cancel_cloud_sync()
                status = 200 if res.get("ok") else 409
                self._json({**res, "state": self.app.snapshot()}, status=status)
            elif route == "/api/traffic/config":
                try:
                    traffic = self.app.configure_traffic(payload)
                except (TypeError, ValueError) as exc:
                    self._json({"ok": False, "error": str(exc)}, 400)
                    return
                self._json({"ok": True, "traffic": traffic, "state": self.app.snapshot()})
            elif route == "/api/retry":
                result = self.app.retry_failures(payload.get("ids") or [])
                self._json({"ok": True, **result, "state": self.app.snapshot()})
            elif route == "/api/retry-account":
                raw_id = payload.get("id")
                item_id = int(raw_id) if raw_id not in {None, ""} else None
                result = self.app.retry_account(payload.get("user") or "", item_id=item_id)
                self._json({"ok": True, **result, "state": self.app.snapshot()})
            elif route == "/api/shortcut/token/rotate":
                if not self.app.auth_required:
                    self._json({"ok": True, "authRequired": False, "token": ""})
                    return
                new_token = self.app.auth.rotate_shortcut_token()
                self.app.add_log("warn", "已重置 iOS 快捷指令 API Token，旧 Token 已立即失效")
                self._json({"ok": True, "authRequired": True, "token": new_token or ""})
            elif route == "/api/remove":
                self.app.remove_items(payload.get("ids") or [])
                self._json({"ok": True, "state": self.app.snapshot()})
            elif route == "/api/clear-done":
                self.app.clear_done()
                self._json({"ok": True, "state": self.app.snapshot()})
            elif route == "/api/discard":
                self.app.discard_failures(payload.get("ids") or [])
                self._json({"ok": True, "state": self.app.snapshot()})
            elif route == "/api/backfill":
                result = self.app.backfill_all()
                self._json({"ok": True, **result, "state": self.app.snapshot()})
            elif route == "/api/thumbs/backfill":
                user = str(payload.get("user") or "").strip().lstrip("@") or None
                if user and not USER_RE.fullmatch(user):
                    self._json({"ok": False, "error": "无效的用户名"}, 400)
                    return
                if self.app.thumb_backfilling:
                    self._json({"ok": False, "busy": True, "error": "缩略图补全正在进行中，请稍候"}, 409)
                    return
                threading.Thread(
                    target=self.app.backfill_cloud_thumbs,
                    kwargs={"user": user},
                    daemon=True,
                ).start()
                self._json({"ok": True, "started": True, "state": self.app.snapshot()})
            elif route == "/api/settings":
                settings = self.app.update_settings(payload)
                self._json({"ok": True, "settings": settings, "state": self.app.snapshot()})
            elif route == "/api/reorder":
                self.app.reorder(payload.get("ids") or [])
                self._json({"ok": True})
            elif route == "/api/open":
                self._open(payload)
                self._json({"ok": True})
            elif route == "/api/quit":
                if self.app.cloud_mode:
                    self._json({"ok": False, "error": "云端服务模式下已禁用远程关停"}, 403)
                    return
                self.app.allow_window_close = True
                self._json({"ok": True})
                threading.Thread(target=self.app.stop.set, daemon=True).start()
                self._close_window_soon()
            else:
                self._json({"ok": False, "error": "unknown route"}, 404)
        except Exception as exc:
            traceback.print_exc()
            self._json({"ok": False, "error": str(exc)}, 500)

    def _close_window_soon(self) -> None:
        def worker() -> None:
            time.sleep(0.25)
            try:
                import webview
                for window in list(getattr(webview, "windows", []) or []):
                    window.destroy()
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _open(self, payload):
        if self.app.cloud_mode or sys.platform != "win32":
            return
        kind = payload.get("kind")
        settings = self.app.settings
        if kind == "dir":
            user = payload.get("user")
            path = Path(settings["output"])
            if user and settings.get("layout") != "flat":
                path = path / user
            path.mkdir(parents=True, exist_ok=True)
            os.startfile(str(path))
        elif kind == "file":
            user = payload.get("user") or ""
            filename = payload.get("filename") or ""
            if filename and filename == Path(filename).name:
                output_root = Path(settings["output"]).resolve()
                target = output_root / user / filename if user else output_root / filename
                if not target.is_file():
                    target = output_root / filename
                if target.is_file():
                    subprocess.Popen(["explorer", "/select,", str(target)])
        elif kind == "page" and payload.get("user"):
            os.startfile(f"https://x.com/{payload['user']}")
        elif kind == "tweet" and payload.get("user") and payload.get("tweetId"):
            os.startfile(
                f"https://x.com/{payload['user']}/status/{payload['tweetId']}"
            )


class ActivatedThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer adopting a pre-bound systemd socket fd."""

    def __init__(self, listen_fd: int, RequestHandlerClass):
        super().__init__(("127.0.0.1", 0), RequestHandlerClass, bind_and_activate=False)
        self.socket.close()
        sock = socket.fromfd(listen_fd, self.address_family, self.socket_type)
        sock.setblocking(True)
        self.socket = sock
        self.server_address = sock.getsockname()
        host, port = self.server_address[:2]
        self.server_name = socket.getfqdn(host)
        self.server_port = port


def _adopt_systemd_listen_fd() -> int | None:
    if os.environ.get("LISTEN_PID", "").strip() != str(os.getpid()):
        return None
    try:
        fds = int(os.environ.get("LISTEN_FDS", "0").strip() or "0")
    except ValueError:
        return None
    if fds < 1:
        return None
    os.environ.pop("LISTEN_PID", None)
    os.environ.pop("LISTEN_FDS", None)
    os.environ.pop("LISTEN_FDNAMES", None)
    return 3  # SD_LISTEN_FDS_START


def serve(app: AppState, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"app": app})
    listen_fd = _adopt_systemd_listen_fd()
    if listen_fd is not None:
        server = ActivatedThreadingHTTPServer(listen_fd, handler)
        try:
            os.close(listen_fd)
        except OSError:
            pass
    else:
        try:
            server = ThreadingHTTPServer((host, port), handler)
        except OSError:
            if port != 0:
                server = ThreadingHTTPServer((host, 0), handler)
            else:
                raise
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _run_set_auth_cli(args: argparse.Namespace) -> int:
    auth_mgr = xdl_auth.AuthManager(AUTH_FILE, AUTH_DB_FILE)
    existing_user = auth_mgr.username() or "admin"
    username = (args.username or "").strip()
    if not username and args.username_file:
        username = Path(args.username_file).read_text(encoding="utf-8").strip()
    if not username:
        if args.password_file or args.password_stdin:
            username = existing_user
        else:
            entered = input(f"管理员用户名 [{existing_user}]: ").strip()
            username = entered or existing_user

    if args.password_file:
        pw_path = Path(args.password_file)
        password = pw_path.read_text(encoding="utf-8").rstrip("\r\n")
    elif args.password_stdin:
        password = sys.stdin.read().rstrip("\r\n")
    else:
        password = getpass.getpass("设置管理员密码（至少 6 位）: ")
        confirm = getpass.getpass("再次输入密码确认: ")
        if password != confirm:
            print("错误: 两次输入的密码不一致", file=sys.stderr)
            return 1

    try:
        res = auth_mgr.set_credentials(username, password, clear_sessions=True)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    print(f"管理员凭据已保存至 {res['path']}（用户名: {res['username']}，所有旧会话已失效）")
    return 0


def _run_retry_failure_cli(args: argparse.Namespace) -> int:
    fid = int(args.retry_failure)
    timeout_sec = max(10, int(getattr(args, "timeout", 180) or 180))
    xdl.ensure_download_store()
    health = xdl.check_sqlite_health()
    if not health.get("ok", True):
        print(json.dumps({"ok": False, "error": "sqlite_integrity_failed", "health": health}, ensure_ascii=False))
        return 1
    cloud_mode = bool(args.cloud or CLOUD_MODE_ENV)
    app = AppState(
        Path(args.state_file),
        cloud_mode=cloud_mode,
        require_auth=False,
        start_background=False,
    )
    info = app._get_disk_usage_info()
    if info.get("lowSpace"):
        app.save()
        print(json.dumps({"ok": False, "error": "disk_low_space", "freeBytes": info.get("freeBytes", 0)}, ensure_ascii=False))
        return 1

    with app.lock:
        target_f = app._find_failure(fid)
        target_user = target_f.get("user") if target_f else None
        owner_id = target_f.get("ownerId") if target_f else None
    if target_f is None:
        app.save()
        print(json.dumps({"ok": False, "error": f"failure {fid} not found"}, ensure_ascii=False))
        return 1

    orig_auto_retry = bool(app.settings.get("autoRetry"))
    with app.lock:
        app.settings["autoRetry"] = False
    try:
        res = app.retry_failures([fid])
        if not res.get("queued"):
            print(json.dumps({"ok": False, "failureId": fid, "retryResult": res}, ensure_ascii=False))
            return 1

        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            app._scheduler_tick()
            with app.lock:
                item = app._find_item(owner_id) if owner_id is not None else None
                done_item = item is None or item.get("status") not in {"active", "waiting"}
            if done_item and not app.cloud_syncing and not app._cloud_dispatch_active:
                break
            time.sleep(0.4)

        with app.lock:
            pending_user = target_user if (target_user and target_user.lstrip("@") in app._pending_cloud_users) else None
        if pending_user and app.settings.get("cloudSyncEnabled"):
            app.sync_to_cloud(user=pending_user.lstrip("@"), trigger="auto")
    finally:
        with app.lock:
            app.settings["autoRetry"] = orig_auto_retry
        app.save()
    with app.lock:
        f_after = app._find_failure(fid)
        item_after = app._find_item(owner_id) if owner_id is not None else None
        pending_cnt = sum(1 for f in app.failures if f.get("status") in {"failed", "queued"})
        done_cnt = sum(1 for f in app.failures if f.get("status") == "done")
    out_info = app._get_disk_usage_info()
    payload = {
        "ok": bool(f_after and f_after.get("status") == "done"),
        "failureId": fid,
        "user": target_user,
        "itemStatus": item_after.get("status") if item_after else None,
        "failureStatus": f_after.get("status") if f_after else None,
        "failureReason": f_after.get("reason") if f_after else None,
        "pendingFailures": pending_cnt,
        "recoveredFailures": done_cnt,
        "freeBytes": out_info.get("freeBytes", 0),
    }
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if payload["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="XDL Web & Desktop App")
    parser.add_argument("--web", action="store_true", help="以网页应用模式启动（默认）")
    parser.add_argument("--desktop", action="store_true", help="使用 PyWebView 原生窗口启动")
    parser.add_argument("--headless", action="store_true", help="仅启动服务，不自动打开浏览器")
    parser.add_argument("--cloud", action="store_true", help="云端服务器模式（锁定本地路径、禁用远程关停、默认直连、开启登录鉴权）")
    parser.add_argument("--require-auth", action="store_true", help="强制开启网页登录鉴权")
    parser.add_argument("--set-auth", action="store_true", help="设置或重置管理员登录用户名与密码后退出")
    parser.add_argument("--backfill-thumbs", action="store_true", help="为已有媒体（含云端文件）补全本地微缩略图后退出")
    parser.add_argument("--retry-failure", type=int, default=0, help="按失败 ID 执行单条恢复重试并退出")
    parser.add_argument("--timeout", type=int, default=180, help="配合 --retry-failure 使用：超时秒数")
    parser.add_argument("--username", default="", help="配合 --set-auth 使用：指定用户名")
    parser.add_argument("--username-file", default="", help="配合 --set-auth 使用：从文件读取用户名")
    parser.add_argument("--password-file", default="", help="配合 --set-auth 使用：从文件读取密码")
    parser.add_argument("--password-stdin", action="store_true", help="配合 --set-auth 使用：从标准输入读取密码")
    parser.add_argument("--host", default="127.0.0.1", help="监听主机地址 (默认 127.0.0.1)")
    parser.add_argument("--lan", action="store_true", help="允许局域网设备（如手机）访问")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"监听端口 (默认 {DEFAULT_PORT})")
    parser.add_argument("--no-open", action="store_true", help="启动网页服务时不自动拉起浏览器")
    parser.add_argument("--state-file", default=str(STATE_FILE))
    parser.add_argument("--idle-timeout", type=int, default=0, help="无操作变化自动退出秒数 (0 表示不自动休眠)")
    args = parser.parse_args()

    if args.set_auth:
        return _run_set_auth_cli(args)

    if args.retry_failure > 0:
        return _run_retry_failure_cli(args)

    if args.backfill_thumbs:
        xdl.ensure_download_store()
        cloud_mode = bool(args.cloud or CLOUD_MODE_ENV)
        app = AppState(
            Path(args.state_file),
            cloud_mode=cloud_mode,
            require_auth=False,
            start_background=False,
        )
        res = app.backfill_cloud_thumbs()
        app.save()
        print(json.dumps(res, ensure_ascii=False))
        return 0 if res.get("ok") else 1

    host = "0.0.0.0" if args.lan else args.host
    use_desktop = bool(args.desktop)
    cloud_mode = bool(args.cloud or CLOUD_MODE_ENV)
    require_auth = bool(args.require_auth or cloud_mode)

    if not args.headless and not use_desktop and args.port > 0:
        existing = detect_running_instance(args.port)
        if existing:
            url = existing.get("url") or f"http://127.0.0.1:{args.port}/"
            print(f"XDL Web 已在运行: {url}", flush=True)
            if not args.no_open:
                webbrowser.open(url)
            return 0

    idle_timeout = args.idle_timeout or int(os.environ.get("XDL_IDLE_TIMEOUT", "0") or "0")
    app = AppState(Path(args.state_file), cloud_mode=cloud_mode, require_auth=require_auth, idle_timeout=idle_timeout)
    server = serve(app, host=host, port=args.port)
    port = server.server_address[1]
    local_url = f"http://127.0.0.1:{port}/"
    lan_ip = detect_lan_ip() if host == "0.0.0.0" else None
    lan_url = f"http://{lan_ip}:{port}/" if lan_ip else None
    app.server_url = local_url
    app.lan_url = lan_url

    print(f"XDL Web: {local_url}", flush=True)
    if lan_url:
        print(f"LAN URL (手机访问): {lan_url}", flush=True)

    if args.headless:
        def _handle_sig(_signum, _frame):
            app.stop.set()
        signal.signal(signal.SIGTERM, _handle_sig)
        signal.signal(signal.SIGINT, _handle_sig)
        try:
            while not app.stop.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            app.shutdown()
            server.shutdown()
            server.server_close()
        return 0

    if not use_desktop:
        if not args.no_open:
            webbrowser.open(local_url)
        try:
            while not app.stop.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            app.shutdown()
            server.shutdown()
        return 0

    try:
        import webview
    except ImportError:
        print("缺少 pywebview，自动切换为浏览器模式...")
        webbrowser.open(local_url)
        try:
            while not app.stop.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass
        app.shutdown()
        server.shutdown()
        return 0

    window = webview.create_window(
        "XDL - X 媒体批量下载器",
        url=local_url,
        width=1280,
        height=860,
        min_size=(980, 640),
        background_color="#090b0f",
        js_api=Bridge(),
    )
    asking = threading.Event()

    def prompt_quit() -> None:
        if asking.is_set():
            return
        asking.set()
        try:
            window.evaluate_js(
                "(function(){"
                "if (typeof window.__xdlQuitPrompt === 'function') "
                "return window.__xdlQuitPrompt();"
                "return null;"
                "})()"
            )
        except Exception:
            traceback.print_exc()
        finally:
            asking.clear()

    def on_closing() -> bool:
        if app.allow_window_close:
            return True
        try:
            snap = app.snapshot()
            busy = bool(snap.get("busy") or snap.get("running"))
        except Exception:
            busy = False
        if not busy:
            app.allow_window_close = True
            return True
        threading.Thread(target=prompt_quit, daemon=True).start()
        return False

    window.events.closing += on_closing
    webview.start()
    app.shutdown()
    server.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
