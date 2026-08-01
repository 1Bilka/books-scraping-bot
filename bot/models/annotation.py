"""A book annotation written from scratch by a model on OpenRouter."""

from __future__ import annotations

import logging
from pathlib import Path

from .base import (
    DEFAULT_CONFIG_DIR,
    DEFAULT_TIMEOUT_MS,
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

MODEL_ENV = "ANNOTATION_MODEL"
PROMPT_FILE = "annotation.md"

# The prompt allows exactly one label, carrying either the annotation or a refusal.
LABEL = "annotation"
MISSING = "missing"


class Annotator:
    """A configured model, prompt and key, ready to describe one book."""

    def __init__(
        self,
        api_key: str,
        prompt: str,
        model: str,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> None:
        self._api_key = api_key
        self.prompt = prompt
        self.model = model
        self.timeout_ms = timeout_ms

    @classmethod
    def from_env(
        cls,
        config_dir: str | Path = DEFAULT_CONFIG_DIR,
        timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ) -> Annotator:
        """Build from the environment and the prompt file, or raise."""
        import_sdk()
        return cls(
            api_key=api_key_from_env(),
            prompt=load_prompt(prompts_dir(config_dir) / PROMPT_FILE),
            model=model_from_env(MODEL_ENV),
            timeout_ms=timeout_ms,
        )

    def annotate(self, book: str, author: str = "") -> str | None:
        """Write an annotation for one book, or return None having logged why not."""
        if not book or not book.strip():
            return None

        book = book.strip()
        log.debug(
            "generating annotation",
            extra={"model": self.model, "book": book, "author": author or None},
        )

        outcome = complete(
            api_key=self._api_key,
            model=self.model,
            prompt=render(self.prompt, book_name=book, author=author.strip()),
            timeout_ms=self.timeout_ms,
        )
        if outcome is None:
            return None

        reply, fields = outcome

        # An unlabelled reply is off-contract: it may be a refusal or a citation
        # dump, so it is dropped rather than stored as an annotation.
        values = split_labelled(reply, (LABEL,))
        if LABEL not in values:
            log.warning(
                "model dropped the annotation label",
                extra={"model": self.model, "book": book, **fields},
            )
            return None

        annotation = values[LABEL]
        if not annotation or is_sentinel(annotation, MISSING):
            # the model could not confirm the book, keep the scraped text
            log.info("model wrote no annotation", extra={"model": self.model, "book": book, **fields})
            return None

        log.info(
            "annotation written",
            extra={"model": self.model, "book": book, "chars": len(annotation), **fields},
        )
        return annotation
