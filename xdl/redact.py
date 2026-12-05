"""Secret redaction utilities for logs, exceptions, and structured payloads."""

from __future__ import annotations

import logging
import re
import threading
import traceback
from collections.abc import Iterable, Mapping
from typing import Any

REDACTED = "[REDACTED]"
MIN_SECRET_LENGTH = 6

# Precompiled redaction rules ordered from more specific structured forms to generic ones.
_PROXY_URL_RE = re.compile(
    r"((?:https?|socks5h?|socks5)://)([^:/@\s]+):([^@\s]+)@",
    re.IGNORECASE,
)
_QUOTED_KV_RE = re.compile(
    r"""(["'])(access_token|refresh_token|client_secret|password|token)\1(\s*:\s*)(["'])([^"'\r\n]+)\4""",
    re.IGNORECASE,
)
_QUOTED_AUTH_HEADER_RE = re.compile(
    r"""(["'])(proxy-authorization|authorization)\1(\s*:\s*)(["'])(?:(bearer|basic|token)\s+)?([^"'\r\n]+)\4""",
    re.IGNORECASE,
)
_QUOTED_COOKIE_HEADER_RE = re.compile(
    r"""(["'])(set-cookie|cookie)\1(\s*:\s*)(["'])([^"'\r\n]+)\4""",
    re.IGNORECASE,
)
_RAW_AUTH_HEADER_RE = re.compile(
    r"\b((?:proxy-authorization|authorization)\s*:\s*)(?:(bearer|basic|token)\s+)?([^\s,;\"'\r\n]+)",
    re.IGNORECASE,
)
_RAW_COOKIE_HEADER_RE = re.compile(
    r"\b((?:set-cookie|cookie)\s*:\s*)([^\r\n]+)",
    re.IGNORECASE,
)
_COOKIE_KV_RE = re.compile(
    r"\b(auth_token|ct0)(\s*[=:]\s*)([\"']?)([^\s\"';,&\r\n]+)\3",
    re.IGNORECASE,
)
_NETSCAPE_COOKIE_ROW_RE = re.compile(
    r"(\t(?:auth_token|ct0)\t)([^\t\r\n]+)",
    re.IGNORECASE,
)
_CB_TOKEN_RE = re.compile(r"\bcb_[A-Za-z0-9_-]{8,}")

_SENSITIVE_MAPPING_KEYS = frozenset(
    {
        "auth_token",
        "ct0",
        "access_token",
        "refresh_token",
        "client_secret",
        "password",
        "token",
        "box_token",
        "hk_proxy_pass",
        "x_cookie_auth_token",
        "x_cookie_ct0",
        "x_cookies_txt_b64",
        "gdrive_client_secret",
        "alert_webhook_token",
        "authorization",
        "proxy_authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
    }
)


def _replace_raw_auth(match: re.Match[str]) -> str:
    prefix = match.group(1)
    scheme = match.group(2)
    if scheme:
        return f"{prefix}{scheme} {REDACTED}"
    return f"{prefix}{REDACTED}"


def _replace_quoted_auth(match: re.Match[str]) -> str:
    q1, key, sep, q2, scheme = match.group(1), match.group(2), match.group(3), match.group(4), match.group(5)
    if scheme:
        return f"{q1}{key}{q1}{sep}{q2}{scheme} {REDACTED}{q2}"
    return f"{q1}{key}{q1}{sep}{q2}{REDACTED}{q2}"


class SecretRedactor:
    """Thread-safe secret scrubber combining pattern rules and registered secret literals."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._secrets: set[str] = set()

    def register(self, secret: str | None) -> None:
        """Register an exact secret literal when its length is at least 6 characters."""
        if not isinstance(secret, str):
            return
        cleaned = secret.strip()
        if len(cleaned) >= MIN_SECRET_LENGTH:
            with self._lock:
                self._secrets.add(cleaned)
        if len(secret) >= MIN_SECRET_LENGTH and secret != cleaned:
            with self._lock:
                self._secrets.add(secret)

    def register_many(self, values: Iterable[str | None]) -> None:
        """Register multiple secret literals."""
        for value in values:
            self.register(value)

    def clear(self) -> None:
        """Remove all registered exact secret literals."""
        with self._lock:
            self._secrets.clear()

    def redact(self, text: str) -> str:
        """Scrub credentials, tokens, cookies, and registered secrets from text."""
        if text is None:
            return ""
        if not isinstance(text, str):
            text = str(text)
        if not text:
            return ""

        result = _PROXY_URL_RE.sub(r"\1***:***@", text)
        result = _QUOTED_AUTH_HEADER_RE.sub(_replace_quoted_auth, result)
        result = _QUOTED_COOKIE_HEADER_RE.sub(rf"\1\2\1\3\4{REDACTED}\4", result)
        result = _QUOTED_KV_RE.sub(rf"\1\2\1\3\4{REDACTED}\4", result)
        result = _RAW_AUTH_HEADER_RE.sub(_replace_raw_auth, result)
        result = _RAW_COOKIE_HEADER_RE.sub(rf"\1{REDACTED}", result)
        result = _COOKIE_KV_RE.sub(rf"\1\2\3{REDACTED}\3", result)
        result = _NETSCAPE_COOKIE_ROW_RE.sub(rf"\1{REDACTED}", result)
        result = _CB_TOKEN_RE.sub(REDACTED, result)

        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            if secret in result:
                result = result.replace(secret, REDACTED)
        return result


GLOBAL_REDACTOR = SecretRedactor()


def register_secrets(*values: str | None) -> None:
    """Register one or more secrets into GLOBAL_REDACTOR."""
    for item in values:
        if isinstance(item, (list, tuple, set, frozenset)):
            GLOBAL_REDACTOR.register_many(item)
        else:
            GLOBAL_REDACTOR.register(item)


def redact_text(text: str, redactor: SecretRedactor | None = None) -> str:
    """Redact secrets from text using the specified redactor or GLOBAL_REDACTOR."""
    active = redactor or GLOBAL_REDACTOR
    return active.redact(text)


def _redact_value(value: Any, redactor: SecretRedactor, *, force_mask: bool = False) -> Any:
    if force_mask:
        if value is None or value == "":
            return value
        if isinstance(value, Mapping):
            return redact_mapping(value, redactor=redactor)
        if isinstance(value, (list, tuple)):
            seq = [_redact_value(v, redactor, force_mask=True) for v in value]
            return tuple(seq) if isinstance(value, tuple) else seq
        return REDACTED
    if isinstance(value, Mapping):
        return redact_mapping(value, redactor=redactor)
    if isinstance(value, list):
        return [_redact_value(v, redactor) for v in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(v, redactor) for v in value)
    if isinstance(value, str):
        return redactor.redact(value)
    return value


def redact_mapping(data: Mapping[Any, Any], redactor: SecretRedactor | None = None) -> dict[Any, Any]:
    """Return a deep-redacted copy of a mapping without mutating the input."""
    active = redactor or GLOBAL_REDACTOR
    out: dict[Any, Any] = {}
    for key, val in data.items():
        key_norm = str(key).strip().lower() if key is not None else ""
        is_sensitive_key = key_norm in _SENSITIVE_MAPPING_KEYS
        out[key] = _redact_value(val, active, force_mask=is_sensitive_key)
    return out


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs record messages, args, stack_info, and exc_info."""

    def __init__(self, redactor: SecretRedactor | None = None) -> None:
        super().__init__()
        self.redactor = redactor or GLOBAL_REDACTOR

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted_msg = record.getMessage()
            record.msg = self.redactor.redact(formatted_msg)
            record.args = None
        except Exception:
            record.msg = self.redactor.redact(str(record.msg))
            if isinstance(record.args, Mapping):
                record.args = redact_mapping(record.args, redactor=self.redactor)
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    self.redactor.redact(a) if isinstance(a, str) else a for a in record.args
                )

        if record.exc_text:
            record.exc_text = self.redactor.redact(record.exc_text)
        elif record.exc_info and record.exc_info != (None, None, None):
            exc_formatted = "".join(traceback.format_exception(*record.exc_info)).rstrip("\r\n")
            record.exc_text = self.redactor.redact(exc_formatted)

        if record.stack_info:
            record.stack_info = self.redactor.redact(str(record.stack_info))
        return True


class RedactingFormatter(logging.Formatter):
    """Logging formatter that scrubs message, formatted args, and exception tracebacks."""

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        style: str = "%",
        redactor: SecretRedactor | None = None,
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt, style=style)
        self.redactor = redactor or GLOBAL_REDACTOR

    def formatException(self, ei: Any) -> str:
        return self.redactor.redact(super().formatException(ei))

    def format(self, record: logging.LogRecord) -> str:
        if record.exc_text:
            record.exc_text = self.redactor.redact(record.exc_text)
        return self.redactor.redact(super().format(record))


__all__ = [
    "GLOBAL_REDACTOR",
    "REDACTED",
    "RedactingFilter",
    "RedactingFormatter",
    "SecretRedactor",
    "redact_mapping",
    "redact_text",
    "register_secrets",
]
