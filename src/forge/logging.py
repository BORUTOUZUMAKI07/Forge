"""Structured local logging with automatic secret redaction."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from forge.safety.redact import redact_text
from forge.types import utc_now_iso


class RedactingFormatter(logging.Formatter):
    """Formats log records as single-line JSON with secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": utc_now_iso(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
        }
        extra_data = getattr(record, "forge_data", None)
        if isinstance(extra_data, dict):
            payload["data"] = {k: redact_text(str(v)) for k, v in extra_data.items()}
        if record.exc_info:
            payload["exception"] = redact_text(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False)


class RedactingConsoleFormatter(logging.Formatter):
    """Human-readable console formatter with secret redaction."""

    def format(self, record: logging.LogRecord) -> str:
        msg = redact_text(record.getMessage())
        return f"[{record.levelname}] {msg}"


def configure_logging(
    *,
    log_file: Path | None = None,
    level: int = logging.INFO,
    enable_console: bool = False,
) -> logging.Logger:
    """Configure the `forge` logger with redacted file (and optional console) handlers."""
    logger = logging.getLogger("forge")
    logger.setLevel(level)
    logger.propagate = False

    # Clear existing handlers to avoid duplicate lines across runs in one process.
    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setLevel(level)
        file_handler.setFormatter(RedactingFormatter())
        logger.addHandler(file_handler)

    if enable_console:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(level)
        console_handler.setFormatter(RedactingConsoleFormatter())
        logger.addHandler(console_handler)

    return logger


def get_logger(name: str = "forge") -> logging.Logger:
    """Return a child logger under the `forge` namespace."""
    if name == "forge" or name.startswith("forge."):
        return logging.getLogger(name)
    return logging.getLogger(f"forge.{name}")
