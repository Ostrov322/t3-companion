"""Structured logging with mandatory secret redaction."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# Patterns that commonly represent secrets or credentials in logs/errors.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Telegram bot tokens: 8-12 digits : 35+ token chars
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{25,}\b"),
    # Telegram Bot API URLs containing bot<token>
    re.compile(r"bot\d{6,12}:[A-Za-z0-9_-]{25,}"),
    # OAuth / Bearer / API keys in headers or key=value pairs
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/-]{12,}=*"),
    re.compile(
        r"(?i)((?:access_token|refresh_token|client_secret|api_key|secret_token|bot_token|password|passwd|authorization)"
        r"[\"']?\s*[:=]\s*[\"']?)([^\"'\s,&}]+)"
    ),
    # Google OAuth tokens / API keys
    re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    # OpenAI / Anthropic / GitHub style keys
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"(/(?:webhooks|interactions)/[0-9]+/)[^/\s?]+"),
    # Discord bot tokens (base64_id.timestamp.hmac)
    re.compile(r"\b[MN][A-Za-z0-9_-]{22,28}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}\b"),
)


class SecretRedactor:
    """Redacts known runtime secrets and common credential patterns from text."""

    def __init__(self) -> None:
        self._literals: list[str] = []

    def register(self, secret: str | None) -> None:
        """Register an exact secret string for unconditional redaction."""
        if not secret:
            return
        cleaned = secret.strip()
        if len(cleaned) >= 6 and cleaned not in self._literals:
            self._literals.append(cleaned)
            # Longest first to avoid partial masking artifacts
            self._literals.sort(key=len, reverse=True)

    def redact(self, text: str) -> str:
        """Return text with all registered secrets and secret patterns scrubbed."""
        if not text:
            return text
        result = text
        for literal in self._literals:
            if literal in result:
                result = result.replace(literal, "[REDACTED]")
        for pattern in _SECRET_PATTERNS:
            if pattern.groups == 2:
                result = pattern.sub(r"\1[REDACTED]", result)
            elif pattern.groups == 1:
                result = pattern.sub(r"\1[REDACTED]", result)
            else:
                result = pattern.sub("[REDACTED]", result)
        return result


# Global redactor shared by logging filters and audit storage.
GLOBAL_REDACTOR = SecretRedactor()


class RedactingFilter(logging.Filter):
    """Logging filter that scrubs secrets from record messages and arguments."""

    def __init__(self, redactor: SecretRedactor = GLOBAL_REDACTOR) -> None:
        super().__init__()
        self._redactor = redactor

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = self._redactor.redact(rendered)
            record.args = None
        except Exception:
            record.msg = self._redactor.redact(str(record.msg))
            record.args = None
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.stack_info:
            record.stack_info = self._redactor.redact(record.stack_info)
        if record.exc_text:
            record.exc_text = self._redactor.redact(record.exc_text)
        return True


def setup_logging(
    level: str = "INFO",
    log_file: str = "",
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 3,
    redactor: SecretRedactor = GLOBAL_REDACTOR,
) -> logging.Logger:
    """Configure root logger with secret redaction and optional rotating file output."""
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(numeric_level)

    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    redacting_filter = RedactingFilter(redactor)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(numeric_level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(redacting_filter)
    root.addHandler(stream_handler)

    if log_file:
        path = Path(log_file).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            filename=path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(numeric_level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(redacting_filter)
        root.addHandler(file_handler)

    return logging.getLogger("t3_companion")


def redact_dict(data: dict[str, Any], redactor: SecretRedactor = GLOBAL_REDACTOR) -> dict[str, Any]:
    """Return a shallow-safe redacted copy of a dictionary for audit/debug output."""
    sensitive_keys = {"token", "secret", "password", "passwd", "api_key", "authorization", "cookie"}
    sanitized: dict[str, Any] = {}
    for key, value in data.items():
        lowered = key.lower()
        if any(marker in lowered for marker in sensitive_keys):
            sanitized[key] = "[REDACTED]"
        elif isinstance(value, str):
            sanitized[key] = redactor.redact(value)
        elif isinstance(value, dict):
            sanitized[key] = redact_dict(value, redactor)
        elif isinstance(value, list):
            sanitized[key] = [
                redactor.redact(item) if isinstance(item, str) else item for item in value
            ]
        else:
            sanitized[key] = value
    return sanitized
