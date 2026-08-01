"""robots.txt checking, on by default and per-site overridable.

Turning it off takes an explicit `respect_robots: false` in the site config, so
the choice is visible in review.
"""

from __future__ import annotations

import logging
from urllib.parse import urljoin, urlparse
from urllib.robotparser import RobotFileParser

from .config import DEFAULT_IMPERSONATE

log = logging.getLogger(__name__)


def _robots_url(url: str) -> str:
    parts = urlparse(url)
    return urljoin(f"{parts.scheme}://{parts.netloc}", "/robots.txt")


def impersonating_fetch(
    url: str, impersonate: str = DEFAULT_IMPERSONATE, proxy: str | None = None, timeout: float = 15.0
) -> str | None:
    """Fetch robots.txt with the same TLS fingerprint the HTTP tier uses.

    On a Cloudflare-fronted site stock urllib is served the block page, and
    RobotFileParser reads a 403 as `disallow_all` - a site that permits us would
    look like a total denial. None on failure lets the caller fail open.
    """
    try:
        from curl_cffi import requests as cffi

        from .fetchers.http import ca_bundle

        response = cffi.get(
            url,
            impersonate=impersonate,
            timeout=timeout,
            verify=ca_bundle(),
            proxies={"http": proxy, "https": proxy} if proxy else None,
        )
    except Exception as exc:
        log.debug("could not fetch robots.txt", extra={"url": url, "error": str(exc)})
        return None

    if response.status_code == 200:
        log.debug("fetched robots.txt", extra={"url": url, "bytes": len(response.text or "")})
        return response.text
    if response.status_code == 404:
        # No robots.txt at all means nothing is disallowed.
        log.debug("no robots.txt; nothing is disallowed", extra={"url": url})
        return ""
    log.debug(
        "robots.txt returned an unexpected status; failing open",
        extra={"url": url, "status": response.status_code},
    )
    return None


def allowed(url: str, fetch, user_agent: str = "*") -> bool:
    """True if robots.txt permits `url`.

    `fetch` is required: RobotFileParser's own reader uses stock urllib, which is
    exactly what gets served the block page this module exists to work around.

    Fails open: an unreachable or unparseable robots.txt is not treated as a denial,
    matching how real crawlers behave.
    """
    robots_url = _robots_url(url)
    try:
        body = fetch(robots_url)
        if body is None:
            return True
        parser = RobotFileParser()
        parser.parse(body.splitlines())
        return parser.can_fetch(user_agent, url)
    except Exception as exc:
        log.debug(
            "robots.txt unavailable, allowing",
            extra={"url": robots_url, "error": str(exc)},
        )
        return True
