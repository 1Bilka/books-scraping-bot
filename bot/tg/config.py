"""Bot settings, read from the environment."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
ALLOWED_IDS_ENV = "TELEGRAM_ALLOWED_IDS"
MAX_BATCH_ENV = "TELEGRAM_MAX_BATCH"
ANNOTATE_ENV = "TELEGRAM_DEFAULT_ANNOTATE"
RESEARCH_ENV = "TELEGRAM_DEFAULT_RESEARCH"

DEFAULT_MAX_BATCH = 20

# Opens the bot to everyone. Spelled out rather than inferred from an empty
# value, so that a half-filled .env cannot do it by accident.
ANYONE = "*"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}

log = logging.getLogger(__name__)


class TelegramConfigError(Exception):
    """A setting is missing or unusable. The bot must not start."""


@dataclass(frozen=True)
class TelegramConfig:
    token: str
    # None means anyone; see ANYONE.
    allowed_ids: frozenset[int] | None
    max_batch: int
    default_annotate: bool
    default_research: bool

    def allows(self, user_id: int) -> bool:
        return self.allowed_ids is None or user_id in self.allowed_ids

    @property
    def audience(self) -> str:
        """How the allowlist reads in a log line."""
        return ANYONE if self.allowed_ids is None else str(len(self.allowed_ids))


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise TelegramConfigError(f"{name} is unset; export it or put it in .env")
    return value


def _flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().casefold()
    if not value:
        return default
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise TelegramConfigError(f"{name} must be true or false, got {value!r}")


def _allowed_ids() -> frozenset[int] | None:
    """Parse the allowlist, or raise. `None` means anyone.

    An empty value is rejected rather than read as "everyone", because a bot open
    to everyone spends your model credit on their books. `*` says so deliberately.
    """
    raw = _required(ALLOWED_IDS_ENV)
    if raw == ANYONE:
        log.warning(
            "bot is open to every telegram user",
            extra={"variable": ALLOWED_IDS_ENV, "value": ANYONE},
        )
        return None

    ids = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            raise TelegramConfigError(
                f"{ALLOWED_IDS_ENV} must be comma-separated numeric ids "
                f"or {ANYONE!r} for everyone, got {part!r}"
            ) from None
    if not ids:
        raise TelegramConfigError(f"{ALLOWED_IDS_ENV} is empty; nobody could use the bot")
    return frozenset(ids)


def _max_batch() -> int:
    value = os.environ.get(MAX_BATCH_ENV, "").strip()
    if not value:
        return DEFAULT_MAX_BATCH
    try:
        limit = int(value)
    except ValueError:
        raise TelegramConfigError(f"{MAX_BATCH_ENV} must be a number, got {value!r}") from None
    if limit < 1:
        raise TelegramConfigError(f"{MAX_BATCH_ENV} must be at least 1, got {limit}")
    return limit


def from_env() -> TelegramConfig:
    return TelegramConfig(
        token=_required(TOKEN_ENV),
        allowed_ids=_allowed_ids(),
        max_batch=_max_batch(),
        default_annotate=_flag(ANNOTATE_ENV, True),
        default_research=_flag(RESEARCH_ENV, True),
    )
