"""Structured logging setup with secret redaction."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from app.tools.audit import _redact_string


def _redact_text(text: str) -> str:
    return _redact_string(text)


class SecretRedactionFilter(logging.Filter):
    """Logging filter that redacts common API token patterns from log messages."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _redact_text(message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        if record.exc_text:
            record.exc_text = _redact_text(record.exc_text)
        return True


class _RedactingFormatter(logging.Formatter):
    """Formatter that also redacts secrets in formatted exception tracebacks."""

    def formatException(self, ei: Any) -> str:
        return _redact_text(super().formatException(ei))


def configure_logging(log_level: str = "INFO", log_dir: Path | None = None) -> logging.Logger:
    """Configure application logging with console and optional file handlers."""
    logger = logging.getLogger("violet_orchestrator")
    logger.setLevel(getattr(logging, log_level.upper(), logging.INFO))
    logger.propagate = False

    if logger.handlers:
        return logger

    formatter = _RedactingFormatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    redaction_filter = SecretRedactionFilter()

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redaction_filter)
    logger.addHandler(stream_handler)

    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_dir / "orchestrator.log", encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redaction_filter)
        logger.addHandler(file_handler)

    # Also attach redaction filter to sibling Violet namespace and root logger handlers
    violet_ns_logger = logging.getLogger("violet")
    if not any(isinstance(f, SecretRedactionFilter) for f in violet_ns_logger.filters):
        violet_ns_logger.addFilter(redaction_filter)
    root_logger = logging.getLogger()
    if not any(isinstance(f, SecretRedactionFilter) for f in root_logger.filters):
        root_logger.addFilter(redaction_filter)

    return logger
