"""Logging setup."""

from __future__ import annotations

import logging
import sys
import time

# Anything already on a LogRecord is structural; everything else came from
# `extra=` and belongs in the key=value tail.
_RESERVED = frozenset(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__
) | {"message", "asctime", "taskName"}

# Abbreviated so every level occupies one column width and the messages line up.
_LEVELS = {"WARNING": "WARN", "CRITICAL": "CRIT"}

_LEVEL_VALUES = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

# Wide enough for the longest name `_short_name` produces.
_NAME_WIDTH = 12

_MAX_VALUE_CHARS = 200


def _short_name(name: str) -> str:
    """`bot.fetchers.http` -> `http`."""
    return name.replace("bot.fetchers.", "").replace("bot.models.", "").replace("bot.", "")


def _render(value: object) -> str:
    if isinstance(value, (list, tuple)):
        text = ",".join(str(item) for item in value)
    else:
        text = str(value)

    if len(text) > _MAX_VALUE_CHARS:
        text = text[: _MAX_VALUE_CHARS - 1] + "…"

    # Quoted only when it would otherwise run into the next pair, so the common
    # case (a tier name, a count, a url) stays unadorned.
    if text == "" or any(char.isspace() for char in text):
        return f"'{text}'"
    return text


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        level = _LEVELS.get(record.levelname, record.levelname)
        line = (
            f"{stamp} {level:<5} {_short_name(record.name):<{_NAME_WIDTH}} "
            f"{record.getMessage()}"
        )

        # A None value carries no information and every optional field would emit
        # one, so dropping them is most of what keeps INFO lines short.
        pairs = [
            f"{key}={_render(value)}"
            for key, value in record.__dict__.items()
            if key not in _RESERVED and value is not None
        ]
        if pairs:
            line += " " + " ".join(pairs)

        if record.exc_info:
            line += "\n" + self.formatException(record.exc_info)
        return line


def setup_logging(level: str = "info") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(TextFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    # LOG_LEVEL from the environment is unvalidated, and setLevel raises on a name
    # it does not know.
    root.setLevel(_LEVEL_VALUES.get(level.strip().upper(), logging.INFO))

    # These libraries are extremely chatty at DEBUG and drown the run trace.
    for noisy in (
        "urllib3",
        "selenium",
        "seleniumbase",
        "curl_cffi",
        "httpx",
        "httpcore",
        "hpack",
        "openrouter",
        "telegram",
        "asyncio",
    ):
        logging.getLogger(noisy).setLevel(max(root.level, logging.WARNING))
