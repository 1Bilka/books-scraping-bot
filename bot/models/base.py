"""Shared OpenRouter plumbing for every model-backed post-process."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Sequence
from pathlib import Path

log = logging.getLogger(__name__)

API_KEY_ENV = "OPENROUTER_API_KEY"

# Prompts live beside the site YAML, so they follow --config-dir.
PROMPTS_SUBDIR = "prompts"
DEFAULT_CONFIG_DIR = "config"

DEFAULT_TIMEOUT_MS = 60_000
RETRY_BUDGET_MS = 30_000
MAX_TOKENS = 10_000

# Attribution, shown against the request on OpenRouter's activity page.
APP_TITLE = "books-scraping-bot"

# Decoration a model may wrap its own sentinel in.
SENTINEL_NOISE = "`'\"*. \t"


class ModelError(Exception):
    """A configuration problem: package missing, no API key, no prompt file.

    Per-request failures deliberately do not raise - see `complete`.
    """


def import_sdk():
    """Import the SDK on use.

    Public so a post-process can fail fast at construction rather than on its
    first request.
    """
    try:
        from openrouter import OpenRouter, errors
        from openrouter.utils import BackoffStrategy, RetryConfig
    except ImportError as exc:  # pragma: no cover - depends on the environment
        raise ModelError(
            "the openrouter package is not installed; pip install -r requirements.txt"
        ) from exc
    return OpenRouter, errors, BackoffStrategy, RetryConfig


def _retry_config(BackoffStrategy, RetryConfig):
    """A bounded version of the SDK's own backoff.

    `status_codes_override` because the SDK retries only 5XX by default, and a 429
    is worth waiting out. `Retry-After` is honoured by the SDK either way.
    """
    return RetryConfig(
        "backoff",
        BackoffStrategy(
            initial_interval=500,
            max_interval=8_000,
            exponent=1.5,
            max_elapsed_time=RETRY_BUDGET_MS,
        ),
        retry_connection_errors=True,
        status_codes_override=["429", "5XX"],
    )


def api_key_from_env() -> str:
    """The shared OpenRouter key, or raise."""
    api_key = os.environ.get(API_KEY_ENV, "").strip()
    if not api_key:
        raise ModelError(f"{API_KEY_ENV} is unset; export it or put it in .env")
    return api_key


def model_from_env(env_name: str) -> str:
    """The model slug for one post-process, or raise.

    Each post-process has its own variable so they can run on different models.
    """
    model = os.environ.get(env_name, "").strip()
    if not model:
        raise ModelError(f"{env_name} is unset; export it or put it in .env")
    return model


def prompts_dir(config_dir: str | Path = DEFAULT_CONFIG_DIR) -> Path:
    return Path(config_dir) / PROMPTS_SUBDIR


def load_prompt(path: str | Path) -> str:
    """Read a prompt template."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ModelError(f"cannot read the prompt at {path}: {exc}") from exc
    if not text:
        raise ModelError(f"the prompt at {path} is empty")
    return text


def render(prompt: str, **values: str) -> str:
    """Substitute `{{name}}` for each keyword.

    Plain `.replace`, not `str.format`: the prompt is prose that may contain
    literal braces.
    """
    for name, value in values.items():
        prompt = prompt.replace("{{" + name + "}}", value)
    return prompt


def is_sentinel(value: str, sentinel: str) -> bool:
    """Whether a value is only the prompt's own "I could not confirm this" marker."""
    return value.casefold().strip(SENTINEL_NOISE) == sentinel


def split_labelled(reply: str, labels: Sequence[str]) -> dict[str, str]:
    """Split a `label: value` reply into its parts.

    A value runs to the next recognised label rather than to end of line, so it
    may span paragraphs. Text before the first label, unknown labels and repeated
    earlier occurrences are dropped.
    """
    canonical = {label.casefold(): label for label in labels}
    pattern = re.compile(
        r"^[ \t>*#-]*(" + "|".join(re.escape(label) for label in labels) + r")[ \t]*:[ \t]*",
        re.MULTILINE | re.IGNORECASE,
    )

    matches = list(pattern.finditer(reply))
    values = {}
    for index, match in enumerate(matches):
        end = matches[index + 1].start() if index + 1 < len(matches) else len(reply)
        values[canonical[match.group(1).casefold()]] = reply[match.end() : end].strip()
    return values


def _brief(exc: Exception) -> str:
    return f"{type(exc).__name__}: {exc}"


def _content_text(content: object) -> str:
    """Flatten an assistant message down to plain text."""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = (getattr(item, "text", None) for item in content)
        return "\n".join(part for part in parts if isinstance(part, str)).strip()
    return ""


def _usage_fields(usage: object) -> dict[str, object]:
    """Token counts and cost for the log line, when the response carried them."""
    fields = {}
    for name in ("prompt_tokens", "completion_tokens", "cost"):
        value = getattr(usage, name, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            fields[name] = value
    return fields


def complete(
    *,
    api_key: str,
    model: str,
    prompt: str,
    timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> tuple[str, dict[str, object]] | None:
    """Send one rendered prompt; return (reply, log fields) or None having logged why not.

    None rather than a fallback string, so the caller can tell it got nothing.
    """
    OpenRouter, errors, BackoffStrategy, RetryConfig = import_sdk()

    try:
        with OpenRouter(
            api_key=api_key,
            x_open_router_title=APP_TITLE,
            timeout_ms=timeout_ms,
        ) as client:
            result = client.chat.send(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=MAX_TOKENS,
                stream=False,
                retries=_retry_config(BackoffStrategy, RetryConfig),
            )
    except (
        errors.UnauthorizedResponseError,
        errors.ForbiddenResponseError,
        errors.PaymentRequiredResponseError,
    ) as exc:
        log.error(
            "openrouter rejected the credentials",
            extra={"model": model, "key_env": API_KEY_ENV, "error": _brief(exc)},
        )
        return None
    except Exception as exc:
        log.warning("model request failed", extra={"model": model, "error": _brief(exc)})
        return None

    choices = getattr(result, "choices", None) or []
    if not choices:
        log.warning("model returned no choices", extra={"model": model})
        return None

    message = choices[0].message

    refusal = getattr(message, "refusal", None)
    if isinstance(refusal, str) and refusal.strip():
        log.warning("model refused", extra={"model": model, "refusal": refusal})
        return None

    reply = _content_text(getattr(message, "content", None))
    fields = {
        "finish_reason": getattr(choices[0], "finish_reason", None),
        **_usage_fields(getattr(result, "usage", None)),
    }
    return reply, fields
