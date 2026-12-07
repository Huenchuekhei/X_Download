"""Error taxonomy, stderr/exception classification, and exponential backoff calculations."""

from __future__ import annotations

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
    match = _RETRY_AFTER_RE.search(text or "")
    if not match:
        return None
    try:
        val = int(match.group(1))
        return val if val > 0 else None
    except ValueError:
        return None


def classify_download_error(text: str, *, used_proxy: bool = False) -> tuple[ErrorType, str, int | None]:
    """Classify gallery-dl / HTTP download stderr into (ErrorType, redacted_summary, retry_after_sec)."""
    redacted = redact_text(text or "")
    summary = _summarize_redacted(redacted)
    lower = redacted.lower()
    retry_after = _parse_retry_after(redacted)

    if (
        "429" in lower
        or "too many requests" in lower
        or "rate limit exceeded" in lower
        or "ratelimitexceeded" in lower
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

    if "no space left" in lower or "enospc" in lower or "disk full" in lower:
        return ErrorType.DISK_LOW, summary, None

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

    if (
        "webviewlink" in lower
        or "link verify" in lower
        or "verify_link" in lower
        or "missing file_id" in lower
        or "drive_primary_url" in lower
    ):
        return ErrorType.DRIVE_LINK_VERIFY_FAILED, summary

    if "no space left" in lower or "enospc" in lower:
        return ErrorType.DISK_LOW, summary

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
]
