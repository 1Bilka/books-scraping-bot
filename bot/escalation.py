"""Tier orchestration: try cheap, escalate only when actually blocked.

A search that genuinely found nothing looks like a block, and launching a browser
to confirm an absence is pure waste. `empty_marker` is what tells the two apart.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .config import Marker, SiteConfig
from .detect import Verdict, classify
from .fetchers.base import FetchError, FetchPlan, FetchResult, Fetcher
from .parse import extract_records
from .throttle import Throttle

log = logging.getLogger(__name__)


@dataclass
class Attempt:
    tier: str
    verdict: Verdict | None
    elapsed_ms: float
    status: int | None = None
    error: str | None = None


@dataclass
class Outcome:
    attempts: list[Attempt] = field(default_factory=list)
    result: FetchResult | None = None
    verdict: Verdict | None = None
    records: list[dict[str, str | None]] = field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        return self.verdict is not None and not self.verdict.blocked

    @property
    def empty(self) -> bool:
        return self.verdict is not None and self.verdict.empty


# Distinguishes "caller said nothing" from an explicit `empty_marker=None`, which
# a detail fetch genuinely wants - a product page has no empty state.
_INHERIT: Any = object()


def run(
    site: SiteConfig,
    fetchers: list[Fetcher],
    plan: FetchPlan,
    throttle: Throttle | None = None,
    *,
    success_marker: Marker | str | None = _INHERIT,
    empty_marker: Marker | str | None = _INHERIT,
    extract: bool = True,
) -> Outcome:
    """Walk the tiers until one serves real content.

    The marker overrides exist for detail fetches: the site's own markers describe
    the search results and are by definition absent there. `extract=False` skips
    parsing for callers that run their own extractor over `outcome.result.html`.
    """
    if success_marker is _INHERIT:
        success_marker = site.success_marker
    if empty_marker is _INHERIT:
        empty_marker = site.empty_marker

    outcome = Outcome()

    for index, fetcher in enumerate(fetchers, start=1):
        log.debug("trying tier", extra={"tier": fetcher.name, "attempt": f"{index}/{len(fetchers)}"})

        if throttle is not None:
            throttle.wait(site.base_url)

        started = time.perf_counter()
        try:
            result = fetcher.fetch(plan)
        except FetchError as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000
            log.warning(
                "tier failed to fetch",
                extra={"tier": fetcher.name, "error": str(exc), "elapsed_ms": round(elapsed_ms)},
            )
            outcome.attempts.append(
                Attempt(tier=fetcher.name, verdict=None, elapsed_ms=elapsed_ms, error=str(exc))
            )
            continue

        verdict = classify(
            result.status,
            result.headers,
            result.html,
            success_marker=success_marker,
            empty_marker=empty_marker,
        )

        log.info(
            "tier responded",
            extra={
                "tier": fetcher.name,
                "status": result.status,
                "elapsed_ms": round(result.elapsed_ms),
                "bytes": len(result.html),
                "blocked": verdict.blocked,
                "reason": verdict.reason,
            },
        )

        log.debug(
            "verdict",
            extra={
                "tier": fetcher.name,
                **verdict.as_log(),
                "retry_after": verdict.retry_after,
                "final_url": result.url,
            },
        )

        outcome.attempts.append(
            Attempt(
                tier=fetcher.name,
                verdict=verdict,
                elapsed_ms=result.elapsed_ms,
                status=result.status,
            )
        )

        if verdict.retry_after and throttle is not None:
            throttle.penalize(site.base_url, verdict.retry_after)

        if not verdict.blocked:
            outcome.result = result
            outcome.verdict = verdict
            if extract and not verdict.empty:
                outcome.records = extract_records(result.html, site.results, site.base_url)
                log.debug(
                    "extracted records",
                    extra={"count": len(outcome.records), "item": site.results.item},
                )
            return outcome

    # Every tier was blocked; keep the last verdict so the caller can report vendor.
    last = next((a.verdict for a in reversed(outcome.attempts) if a.verdict), None)
    outcome.verdict = last
    return outcome
