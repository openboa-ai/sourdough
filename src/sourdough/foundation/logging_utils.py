"""Pure-stdlib scrubbed structured logging utilities (Tier 0, zero external dependencies).

All emitted messages and structured fields pass through ``foundation.scrubbing`` so
raw credentials, Bearer tokens, URL secrets, PEM keys, or invisible control characters
never reach stderr or log handlers.
"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

from .scrubbing import scrub_secret_patterns, scrub_structured_value

_ROOT_LOGGER_NAME = "sourdough"


def get_logger(name: str) -> logging.Logger:
    """Return a child logger under the ``sourdough`` package hierarchy."""
    clean = (name or _ROOT_LOGGER_NAME).strip()
    if clean == _ROOT_LOGGER_NAME or clean.startswith(f"{_ROOT_LOGGER_NAME}."):
        return logging.getLogger(clean)
    return logging.getLogger(f"{_ROOT_LOGGER_NAME}.{clean}")


def scrub_log_text(text: str) -> str:
    """Scrub secret patterns and invisible control characters from a log string."""
    return scrub_secret_patterns(str(text or ""))


def log_scrubbed(
    logger: logging.Logger,
    level: int,
    event: str,
    **fields: Any,
) -> None:
    """Emit a single-line scrubbed structured log record if ``logger`` is enabled for ``level``."""
    if not logger.isEnabledFor(level):
        return
    clean_event = scrub_secret_patterns(str(event or ""))
    if fields:
        scrubbed_fields = scrub_structured_value(fields)
        encoded = json.dumps(
            scrubbed_fields,
            sort_keys=True,
            separators=(",", ":"),
            default=lambda obj: scrub_secret_patterns(str(obj)),
        )
        logger.log(level, "%s %s", clean_event, encoded)
    else:
        logger.log(level, "%s", clean_event)


def configure_logging(level_name: str = "WARNING") -> None:
    """Configure stderr logging for CLI daemon execution without duplicating handlers."""
    clean_level = str(level_name or "WARNING").strip().upper()
    numeric_level = getattr(logging, clean_level, logging.WARNING)
    if not isinstance(numeric_level, int):
        numeric_level = logging.WARNING
    pkg_logger = logging.getLogger(_ROOT_LOGGER_NAME)
    pkg_logger.setLevel(numeric_level)
    has_stream = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.NullHandler)
        for h in pkg_logger.handlers
    )
    if not has_stream:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
        )
        pkg_logger.addHandler(handler)


__all__ = [
    "configure_logging",
    "get_logger",
    "log_scrubbed",
    "scrub_log_text",
]
