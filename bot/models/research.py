"""Record fields looked up on the web by a search-capable model on OpenRouter.

One model, one prompt, one request per book: the prompt asks for every field at
once and labels each value, so adding a field is an entry in `FIELDS` plus a
section in the prompt.
"""

from __future__ import annotations

import logging
from pathlib import Path

from .base import (
    DEFAULT_CONFIG_DIR,
    api_key_from_env,
    complete,
    import_sdk,
    is_sentinel,
    load_prompt,
    model_from_env,
    prompts_dir,
    render,
    split_labelled,
)

log = logging.getLogger(__name__)

MODEL_ENV = "RESEARCH_MODEL"
PROMPT_FILE = "research.md"

# What the prompt returns for a field it cannot confirm.
NOT_FOUND = "not found"

# Longer than the shared default: one request searches the web for every field.
TIMEOUT_MS = 180_000

# Record fields the prompt labels, in the order it emits them.
FIELDS = (
    "first_publish_year",
    "UKR_publish_year",
    "original_language",
    "synonym",
    "series",
    "num_in_series",
    "cycle",
    "format",
)


class Researcher:
    """A configured model, prompt and key, ready to look one book up."""

    def __init__(
        self,
        api_key: str,
        prompt: str,
        model: str,
        timeout_ms: int = TIMEOUT_MS,
    ) -> None:
        self._api_key = api_key
        self.prompt = prompt
        self.model = model
        self.timeout_ms = timeout_ms
        self.fields = FIELDS

    @classmethod
    def from_env(
        cls,
        config_dir: str | Path = DEFAULT_CONFIG_DIR,
        timeout_ms: int = TIMEOUT_MS,
    ) -> Researcher:
        """Build from the environment and the prompt file, or raise."""
        import_sdk()
        return cls(
            api_key=api_key_from_env(),
            prompt=load_prompt(prompts_dir(config_dir) / PROMPT_FILE),
            model=model_from_env(MODEL_ENV),
            timeout_ms=timeout_ms,
        )

    def research(self, book: str, author: str = "") -> dict[str, str]:
        """Look up every field; omit the ones that came back empty or unconfirmed.

        An omitted field leaves whatever the scrape produced untouched.
        """
        if not book or not book.strip():
            return {}

        book = book.strip()
        author = author.strip()
        log.debug(
            "researching book",
            extra={"model": self.model, "book": book, "author": author or None},
        )

        outcome = complete(
            api_key=self._api_key,
            model=self.model,
            prompt=render(self.prompt, book_name=book, author=author),
            timeout_ms=self.timeout_ms,
        )
        if outcome is None:
            return {}

        reply, fields = outcome
        values = split_labelled(reply, FIELDS)
        if not values:
            log.warning(
                "model labelled no fields",
                extra={"model": self.model, "book": book, **fields},
            )
            return {}

        found = {}
        for field in FIELDS:
            value = values.get(field, "")
            if not value or is_sentinel(value, NOT_FOUND):
                log.info(
                    "field not confirmed",
                    extra={"model": self.model, "field": field, "book": book},
                )
                continue
            log.info(
                "field researched",
                extra={"model": self.model, "field": field, "value": value},
            )
            found[field] = value

        log.info(
            "book researched",
            extra={"model": self.model, "book": book, "found": len(found), **fields},
        )
        return found
