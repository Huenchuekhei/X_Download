"""Redacted rotating-file and stream logging setup for xdl components."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from xdl.config import AppConfig
from xdl.redact import GLOBAL_REDACTOR, RedactingFilter, RedactingFormatter, SecretRedactor

_MAX_LOG_BYTES = 10 * 1024 * 1024  # 10 MB
_BACKUP_COUNT = 5
_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def setup_logging(
    cfg: AppConfig,
    component: str = "xdl",
    *,
    redactor: SecretRedactor | None = None,
) -> logging.Logger:
    """Configure a component logger with rotating file (10 MB x 5) and stderr stream handlers."""
    active_redactor = redactor or GLOBAL_REDACTOR
    log_dir = Path(cfg.log_dir) if cfg.log_dir else (Path(cfg.xdl_home) / "logs")
    log_dir.mkdir(parents=True, exist_ok=True)

    safe_component = component.strip().replace("/", "_").replace("\\", "_") or "xdl"
    logger = logging.getLogger(safe_component)

    level_name = str(cfg.log_level or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logger.setLevel(level)
    logger.propagate = False

    # Replace existing handlers cleanly to avoid duplicates across repeated setup calls.
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass

    formatter = RedactingFormatter(_LOG_FORMAT, redactor=active_redactor)
    log_filter = RedactingFilter(redactor=active_redactor)

    file_handler = RotatingFileHandler(
        log_dir / f"{safe_component}.log",
        maxBytes=_MAX_LOG_BYTES,
        backupCount=_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    file_handler.addFilter(log_filter)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(log_filter)

    logger.addHandler(file_handler)
    logger.addHandler(stream_handler)
    return logger


__all__ = ["setup_logging"]
