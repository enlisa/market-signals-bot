"""
Logging setup that prevents secrets from reaching the logs.

python-telegram-bot uses httpx, which logs request URLs at INFO level.
The Telegram URL contains the bot token ("/bot<id>:<secret>/getUpdates").
This module:
  * raises the httpx / httpcore / telegram loggers to WARNING, and
  * redacts known secret patterns and the actual secret values from
    every formatted log line, including exception tracebacks.
"""

import logging
import os
import re

TOKEN_URL_PATTERN = re.compile(r"(bot)\d{5,}:[A-Za-z0-9_\-]{10,}")
BARE_TOKEN_PATTERN = re.compile(r"\b\d{8,12}:[A-Za-z0-9_\-]{30,}\b")
AUTH_HEADER_PATTERN = re.compile(
    r"(authorization\s*[=:]\s*)(?:(?:apikey|bearer|basic)\s+)?\S+",
    re.IGNORECASE,
)
API_KEY_PARAM_PATTERN = re.compile(
    r"(api[_-]?key\s*[=:]\s*)\S+",
    re.IGNORECASE,
)
API_KEY_SCHEME_PATTERN = re.compile(
    r"(\bapikey\s+)\S+",
    re.IGNORECASE,
)

SECRET_ENV_NAMES = (
    "TELEGRAM_BOT_TOKEN",
    "TWELVE_DATA_API_KEY",
    "ANTHROPIC_API_KEY",
)

REDACTED = "***REDACTED***"


def _secret_values():
    values = []

    for name in SECRET_ENV_NAMES:
        value = os.getenv(name)

        if value and len(value.strip()) >= 6:
            values.append(value.strip())

    return values


def redact(text):
    if not text:
        return text

    text = str(text)

    for secret in _secret_values():
        text = text.replace(secret, REDACTED)

    text = TOKEN_URL_PATTERN.sub(r"\1" + REDACTED, text)
    text = BARE_TOKEN_PATTERN.sub(REDACTED, text)
    for pattern in (
        AUTH_HEADER_PATTERN,
        API_KEY_PARAM_PATTERN,
        API_KEY_SCHEME_PATTERN,
    ):
        text = pattern.sub(
            lambda m: f"{m.group(1)}{REDACTED}",
            text,
        )

    return text


class RedactingFormatter(logging.Formatter):
    """Redacts the fully formatted record, traceback included."""

    def format(self, record):
        return redact(super().format(record))


def configure_logging(level=logging.INFO):
    handler = logging.StreamHandler()
    handler.setFormatter(
        RedactingFormatter(
            "%(asctime)s | %(levelname)s | %(name)s | %(message)s"
        )
    )

    root = logging.getLogger()

    # Replace handlers so that nothing bypasses the redacting formatter.
    for existing in list(root.handlers):
        root.removeHandler(existing)

    root.addHandler(handler)
    root.setLevel(level)

    for noisy in (
        "httpx",
        "httpcore",
        "telegram",
        "telegram.ext",
        "apscheduler",
        "urllib3",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    return handler
