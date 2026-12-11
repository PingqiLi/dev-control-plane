"""Bounded rotating file logging helpers for DCP long-running services."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .errors import ValidationError

DEFAULT_LOG_MAX_BYTES: int = 20 * 1024 * 1024  # 20 MiB per log file
DEFAULT_LOG_BACKUP_COUNT: int = 5
DEFAULT_LOG_FORMAT: str = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_HANDLER_MARKER_ATTR = "_dcp_rotating_handler"


def configure_rotating_file_logging(
    log_path: str | Path,
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    level: int = logging.INFO,
    logger_name: str | None = None,
    replace_existing: bool = True,
) -> RotatingFileHandler:
    """Attach a bounded `RotatingFileHandler` to `logger_name` (root logger when None).

    Automatically creates parent directories and replaces any prior DCP rotating handler
    on the target logger when `replace_existing=True` to avoid duplicate lines or FD leaks.
    """
    if max_bytes <= 0:
        raise ValidationError(f"log max_bytes must be > 0, got {max_bytes}")
    if backup_count < 1:
        raise ValidationError(
            f"log backup_count must be >= 1 for bounded rotation (RotatingFileHandler does not rotate when backupCount=0), got {backup_count}"
        )

    target = Path(log_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)

    handler = RotatingFileHandler(
        filename=str(target),
        maxBytes=int(max_bytes),
        backupCount=int(backup_count),
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(logging.Formatter(DEFAULT_LOG_FORMAT))
    setattr(handler, _HANDLER_MARKER_ATTR, True)

    target_logger = logging.getLogger(logger_name)
    if replace_existing:
        for existing in list(target_logger.handlers):
            if getattr(existing, _HANDLER_MARKER_ATTR, False):
                target_logger.removeHandler(existing)
                try:
                    existing.flush()
                    existing.close()
                except Exception:
                    pass

    if target_logger.level == logging.NOTSET or target_logger.level > level:
        target_logger.setLevel(level)
    target_logger.addHandler(handler)
    return handler


def close_rotating_handler(
    handler: RotatingFileHandler | None,
    *,
    logger_name: str | None = None,
) -> None:
    """Detach and close a rotating file handler cleanly."""
    if handler is None:
        return
    target_logger = logging.getLogger(logger_name)
    if handler in target_logger.handlers:
        target_logger.removeHandler(handler)
    try:
        handler.flush()
    finally:
        handler.close()
