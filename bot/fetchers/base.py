"""The Fetcher contract.

Every tier turns a query into an HTML string plus whatever response metadata it can
supply. One return type across tiers lets a single parser and block-classifier
serve all of them, so a third tier is just another implementation of this protocol.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from ..config import SiteConfig


class FetchError(RuntimeError):
    """The tier could not produce a response at all (DNS, timeout, driver crash)."""


@dataclass
class FetchPlan:
    site: SiteConfig
    book: str
    author: str = ""
    proxy: str | None = None
    profile_path: str | None = None
    screenshot_path: str | None = None
    url_override: str | None = None
    # A detail fetch lands straight on a URL, so the site's search-typing steps
    # must not run: they would type the query into that page's search box and
    # navigate right back off it which then surfaces as a missing success marker,
    # a block that never actually happened.
    skip_steps: bool = False
    rng: random.Random = field(default_factory=random.Random)


@dataclass
class FetchResult:
    tier: str
    html: str
    url: str
    status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    elapsed_ms: float = 0.0


@runtime_checkable
class Fetcher(Protocol):
    name: str

    def fetch(self, plan: FetchPlan) -> FetchResult: ...
