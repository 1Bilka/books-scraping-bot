"""Tier 1: plain HTTP with a real browser's TLS fingerprint.

Header spoofing alone is useless: anti-bot vendors fingerprint the TLS ClientHello
(JA3/JA4) and HTTP/2 frame ordering, where Python's stock stack is unmistakable
whatever User-Agent it claims. curl_cffi impersonates a browser at that layer, at
roughly 1/100th the cost of launching one.
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from functools import lru_cache
from pathlib import Path

from ..config import DEFAULT_IMPERSONATE, render_url
from .base import FetchError, FetchPlan, FetchResult

log = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def ca_bundle() -> str | bool:
    """Locate a CA bundle for libcurl.

    A corporate TLS-inspection proxy (Zscaler, Netskope) exports a bundle holding
    *only* its own root, so the public roots and the corporate one are concatenated
    rather than chosen between - picking either alone breaks half the web.
    """
    corporate = next(
        (
            os.environ[var]
            for var in ("CURL_CA_BUNDLE", "SSL_CERT_FILE", "REQUESTS_CA_BUNDLE")
            if os.environ.get(var) and os.path.exists(os.environ[var])
        ),
        None,
    )
    try:
        import certifi

        public = certifi.where()
    except ImportError:
        public = None

    if not public:
        return corporate or True
    if not corporate or os.path.realpath(corporate) == os.path.realpath(public):
        return public

    try:
        handle, path = tempfile.mkstemp(prefix="bot-ca-", suffix=".pem")
        os.close(handle)
        merged = Path(path)
        merged.write_text(
            Path(public).read_text(encoding="utf-8")
            + "\n"
            + Path(corporate).read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        log.debug("merged corporate CA into the public bundle", extra={"corporate": corporate})
        return str(merged)
    except OSError as exc:
        log.warning(
            "could not merge CA bundles, falling back to public roots",
            extra={"error": str(exc)},
        )
        return public


class HttpFetcher:
    name = "http"

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout

    def fetch(self, plan: FetchPlan) -> FetchResult:
        tier = plan.site.http
        if tier is None and not plan.url_override:
            raise FetchError("site config defines no 'http' tier")

        if plan.url_override:
            url = plan.url_override
            impersonate = tier.impersonate if tier else DEFAULT_IMPERSONATE
            extra_headers = dict(tier.headers) if tier else {}
        else:
            url = render_url(tier.url, book=plan.book, author=plan.author)
            impersonate = tier.impersonate
            extra_headers = dict(tier.headers)

        try:
            from curl_cffi import requests as cffi
        except ImportError as exc:  # pragma: no cover - environment problem
            raise FetchError(f"curl_cffi is not installed: {exc}") from exc

        proxies = {"http": plan.proxy, "https": plan.proxy} if plan.proxy else None

        log.debug(
            "http GET",
            extra={
                "url": url,
                "impersonate": impersonate,
                "headers": sorted(extra_headers) or None,
                "proxied": bool(plan.proxy),
            },
        )

        started = time.perf_counter()
        try:
            response = cffi.get(
                url,
                impersonate=impersonate,
                headers=extra_headers or None,
                proxies=proxies,
                timeout=self.timeout,
                allow_redirects=True,
                verify=ca_bundle(),
            )
        except Exception as exc:
            raise FetchError(f"http tier request failed: {exc}") from exc
        elapsed_ms = (time.perf_counter() - started) * 1000

        return FetchResult(
            tier=self.name,
            html=response.text or "",
            url=str(response.url),
            status=response.status_code,
            headers={str(k).lower(): str(v) for k, v in dict(response.headers).items()},
            elapsed_ms=elapsed_ms,
        )
