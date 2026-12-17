"""Error taxonomy, stderr/exception classification, and exponential backoff calculations."""

from __future__ import annotations

import errno
import random
import re
from enum import Enum
from typing import TYPE_CHECKING

from xdl.redact import redact_text

if TYPE_CHECKING:
    from xdl.config import AppConfig


class ErrorType(str, Enum):
    RATE_LIMIT_429 = "rate_limit_429"
    NETWORK_TIMEOUT = "network_timeout"
    NETWORK_ERROR = "network_error"
    PROXY_ERROR = "proxy_error"
    DRIVE_RATE_LIMIT = "drive_rate_limit"
    DRIVE_UPLOAD_ERROR = "drive_upload_error"
    DRIVE_LINK_VERIFY_FAILED = "drive_link_verify_failed"
    AUTH_COOKIE_EXPIRED = "auth_cookie_expired"
    PROTECTED_ACCOUNT_BLOCKED = "protected_account_blocked"
    PROXY_NOT_CONFIGURED = "proxy_not_configured"
    DISK_LOW = "disk_low"
    NOT_FOUND_404 = "not_found_404"
    BOX_LIFECYCLE_ERROR = "box_lifecycle_error"
    UNKNOWN = "unknown"


PERMANENT_ERROR_TYPES: frozenset[ErrorType] = frozenset({ErrorType.NOT_FOUND_404})

_RETRY_AFTER_RE = re.compile(r"retry[-_\s]*after\s*[:=]\s*(\d+)", re.IGNORECASE)
_WAITING_RATE_LIMIT_RE = re.compile(
    r"waiting\s+(?:for\s+)?(\d+)\s*(?:s|sec|secs|second|seconds)\b.*rate[\s_-]*limit",
    re.IGNORECASE | re.DOTALL,
)
_SUSPENDED_ACCOUNT_RE = re.compile(
    r"\buser\b[^.\n]{0,60}\bis\s+suspended\b|"
    r"\baccount\s+(?:is\s+|has\s+been\s+)?suspended\b|"
    r"\bsuspended\s+account\b|"
    r"\baccount\s+suspended\b",
    re.IGNORECASE,
)
_DISK_FULL_RE = re.compile(
    r"\berrno\s*28\b|"
    r"\benospc\b|"
    r"no\s+space\s+left(?:\s+on\s+device)?|"
    r"database\s+or\s+disk\s+is\s+full|"
    r"disk\s+(?:is\s+)?full|"
    r"not\s+enough\s+(?:disk\s+)?space|"
    r"out\s+of\s+disk\s+space|"
    r"磁盘空间不足|"
    r"设备空间不足",
    re.IGNORECASE,
)
_DISK_FULL_ERRNOS = frozenset({errno.ENOSPC, 28, getattr(errno, "EDQUOT", 122)})


def is_disk_full_error(exc_or_text: BaseException | str | None) -> bool:
    """Return True if an exception or error text indicates local disk exhaustion (ENOSPC/Errno 28)."""
    if exc_or_text is None:
        return False

    if isinstance(exc_or_text, BaseException):
        visited: set[int] = set()
        cur: BaseException | None = exc_or_text
        while cur is not None and id(cur) not in visited:
            visited.add(id(cur))
            if isinstance(cur, OSError) and getattr(cur, "errno", None) in _DISK_FULL_ERRNOS:
                return True
            cur = cur.__cause__ or cur.__context__
        text = str(exc_or_text)
    else:
        text = str(exc_or_text)

    lower = text.lower()
    if "storagequotaexceeded" in lower or "insufficient storage" in lower:
        return False
    return bool(_DISK_FULL_RE.search(text))


def _summarize_redacted(text: str, max_len: int = 300) -> str:
    cleaned = redact_text(text or "")
    lines = [line.strip() for line in cleaned.splitlines() if line.strip()]
    summary = " | ".join(lines[:3]) if lines else "unknown error"
    if len(summary) > max_len:
        return summary[: max_len - 3] + "..."
    return summary


class XdlError(Exception):
    """Base structured error carrying a classified ErrorType and optional Retry-After hint."""

    default_error_type: ErrorType = ErrorType.UNKNOWN

    def __init__(
        self,
        error_type: ErrorType | str,
        message: str | None = None,
        *,
        retry_after_sec: int | None = None,
        permanent: bool = False,
    ) -> None:
        if message is None:
            resolved_type = self.default_error_type
            raw_message = str(error_type)
        else:
            resolved_type = error_type if isinstance(error_type, ErrorType) else ErrorType(str(error_type))
            raw_message = message
        safe_message = redact_text(raw_message)
        self.error_type: ErrorType = resolved_type
        self.message: str = safe_message
        self.retry_after_sec: int | None = retry_after_sec
        self.permanent: bool = bool(permanent or (resolved_type in PERMANENT_ERROR_TYPES))
        super().__init__(safe_message)


class ProxyNotConfiguredError(XdlError):
    default_error_type = ErrorType.PROXY_NOT_CONFIGURED


class DownloadError(XdlError):
    default_error_type = ErrorType.NETWORK_ERROR


class DriveUploadError(XdlError):
    default_error_type = ErrorType.DRIVE_UPLOAD_ERROR


class BoxLifecycleError(XdlError):
    default_error_type = ErrorType.BOX_LIFECYCLE_ERROR


def _parse_retry_after(text: str) -> int | None:
    raw = text or ""
    match = _RETRY_AFTER_RE.search(raw) or _WAITING_RATE_LIMIT_RE.search(raw)
    if not match:
        return None
    try:
        val = int(match.group(1))
        return val if val > 0 else None
    except ValueError:
        return None


def is_account_unavailable_error(error_type: ErrorType, error_message: str = "") -> bool:
    """Return True when a probe failure indicates the account itself is suspended or nonexistent."""
    if error_type != ErrorType.NOT_FOUND_404:
        return False
    lower = (error_message or "").lower()
    if "no status found" in lower or "status deleted" in lower:
        return False
    return True


def classify_download_error(text: str, *, used_proxy: bool = False) -> tuple[ErrorType, str, int | None]:
    """Classify gallery-dl / HTTP download stderr into (ErrorType, redacted_summary, retry_after_sec)."""
    redacted = redact_text(text or "")
    summary = _summarize_redacted(redacted)
    lower = redacted.lower()
    retry_after = _parse_retry_after(redacted)

    if is_disk_full_error(redacted):
        return ErrorType.DISK_LOW, summary, None

    if (
        "429" in lower
        or "too many requests" in lower
        or "rate limit" in lower
        or "rate-limit" in lower
        or "ratelimit" in lower
    ):
        return ErrorType.RATE_LIMIT_429, summary, retry_after

    if (
        "404" in lower
        or "not found" in lower
        or "notfounderror" in lower
        or "could not be found" in lower
        or "user not found" in lower
        or "no status found" in lower
        or "does not exist" in lower
        or "status deleted" in lower
        or "account has been suspended" in lower
        or "has been suspended" in lower
        or bool(_SUSPENDED_ACCOUNT_RE.search(redacted))
    ):
        return ErrorType.NOT_FOUND_404, summary, None

    if (
        "401" in lower
        or "unauthorized" in lower
        or "could not authenticate" in lower
        or "bad authentication data" in lower
        or "invalid or expired token" in lower
        or "login required" in lower
        or "authenticated cookies needed" in lower
        or "account temporarily locked" in lower
        or "cookie" in lower and ("expired" in lower or "invalid" in lower)
    ):
        return ErrorType.AUTH_COOKIE_EXPIRED, summary, None

    if (
        "403" in lower
        or "protected" in lower
        or "blocked your account" in lower
        or "unable to view" in lower
        or "blocked from viewing" in lower
        or "not authorized to view" in lower
        or "unable to retrieve tweets from this timeline" in lower
    ):
        return ErrorType.PROTECTED_ACCOUNT_BLOCKED, summary, None

    if (
        "proxyerror" in lower
        or "proxy authentication required" in lower
        or "407" in lower
        or "tunnel connection failed" in lower
        or "socks" in lower
        or "cannot connect to proxy" in lower
        or (used_proxy and ("proxy" in lower or "connection refused" in lower or "timed out" in lower))
    ):
        return ErrorType.PROXY_ERROR, summary, None

    if (
        "timed out" in lower
        or "timeout" in lower
        or "readtimeout" in lower
        or "connecttimeout" in lower
        or "etimedout" in lower
    ):
        return ErrorType.NETWORK_TIMEOUT, summary, None

    if (
        "connectionerror" in lower
        or "connectionreset" in lower
        or "connection reset" in lower
        or "connectionrefused" in lower
        or "connection refused" in lower
        or "nameresolutionerror" in lower
        or "temporary failure in name resolution" in lower
        or "ssl" in lower
        or "eof occurred" in lower
        or "remotedisconnected" in lower
        or "502" in lower
        or "503" in lower
        or "504" in lower
        or "network is unreachable" in lower
    ):
        return ErrorType.NETWORK_ERROR, summary, None

    return ErrorType.UNKNOWN, summary, retry_after


def classify_drive_error(text: str) -> tuple[ErrorType, str]:
    """Classify rclone / Google Drive API stderr into (ErrorType, redacted_summary)."""
    redacted = redact_text(text or "")
    summary = _summarize_redacted(redacted)
    lower = redacted.lower()

    if (
        "ratelimitexceeded" in lower
        or "userratelimitexceeded" in lower
        or "429" in lower
        or "too many requests" in lower
        or "pacer" in lower
        or ("quota" in lower and "exceeded" in lower)
    ):
        return ErrorType.DRIVE_RATE_LIMIT, summary

    if is_disk_full_error(redacted):
        return ErrorType.DISK_LOW, summary

    if (
        "webviewlink" in lower
        or "link verify" in lower
        or "verify_link" in lower
        or "missing file_id" in lower
        or "drive_primary_url" in lower
    ):
        return ErrorType.DRIVE_LINK_VERIFY_FAILED, summary

    return ErrorType.DRIVE_UPLOAD_ERROR, summary


_DRIVE_ERROR_TYPES = frozenset(
    {
        ErrorType.DRIVE_RATE_LIMIT,
        ErrorType.DRIVE_UPLOAD_ERROR,
        ErrorType.DRIVE_LINK_VERIFY_FAILED,
    }
)


def compute_backoff_seconds(
    error_type: ErrorType,
    retry_count: int,
    cfg: AppConfig,
    *,
    retry_after_sec: int | None = None,
    jitter: bool = True,
) -> float:
    """Compute exponential backoff seconds with differentiated bases, Retry-After floor, and +-20% jitter."""
    if error_type == ErrorType.RATE_LIMIT_429:
        base = float(cfg.backoff_429_base_sec)
    elif error_type in _DRIVE_ERROR_TYPES:
        base = float(cfg.backoff_drive_base_sec)
    else:
        base = float(cfg.backoff_net_base_sec)

    exponent = max(0, int(retry_count) - 1)
    delay = min(float(cfg.backoff_max_sec), base * (2**exponent))

    floor = float(retry_after_sec) if retry_after_sec and retry_after_sec > 0 else 0.0
    if floor > delay:
        delay = floor

    if jitter:
        delay = delay * random.uniform(0.8, 1.2)
        if floor > 0.0:
            delay = max(floor, delay)
        if floor <= float(cfg.backoff_max_sec):
            delay = min(float(cfg.backoff_max_sec), delay)

    return round(delay, 3)


__all__ = [
    "BoxLifecycleError",
    "DownloadError",
    "DriveUploadError",
    "ErrorType",
    "PERMANENT_ERROR_TYPES",
    "ProxyNotConfiguredError",
    "XdlError",
    "classify_download_error",
    "classify_drive_error",
    "compute_backoff_seconds",
    "is_account_unavailable_error",
    "is_disk_full_error",
]
