"""Classify a response as served / challenged / blocked and name the vendor.

Instead of a bare 403, the run log says which anti-bot product answered and which
signal gave it away.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .config import Marker
from .parse import marker_present

# Below this, a 200 response is a stub (challenge shell, empty shell page) rather
# than real content.
MIN_PLAUSIBLE_BODY = 500


@dataclass(frozen=True)
class Verdict:
    blocked: bool
    reason: str
    vendor: str | None = None
    challenge: bool = False
    empty: bool = False
    retry_after: float | None = None

    def as_log(self) -> dict[str, object]:
        return {
            "blocked": self.blocked,
            "reason": self.reason,
            "vendor": self.vendor,
            "challenge": self.challenge,
            "empty": self.empty,
        }


# (vendor, challenge?, header keys, body regexes). Header hits are far more
# reliable than body text, so they are checked first within each vendor.
_VENDOR_SIGNATURES: tuple[tuple[str, bool, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "cloudflare",
        True,
        ("cf-mitigated",),
        (
            r"<title>\s*just a moment",
            r"challenge-platform",
            r"__cf_chl",
            r"cf-browser-verification",
            r"turnstile",
            r"cdn-cgi/challenge",
        ),
    ),
    (
        "datadome",
        True,
        ("x-datadome", "x-datadome-cid"),
        (r"geo\.captcha-delivery\.com", r"datadome", r"dd_cookie"),
    ),
    (
        "perimeterx",
        True,
        ("x-px", "x-px-block"),
        (r"px-captcha", r"_pxhd", r"perimeterx", r"captcha\.px-cloud\.net"),
    ),
    (
        "akamai",
        False,
        ("x-akamai-transformed",),
        (r"akamaighost", r"reference\s*#\d+\.\w+", r"_abck"),
    ),
    (
        # Not x-cdn: unrelated CDNs send it, and a false hit costs a browser launch.
        "imperva",
        True,
        ("x-iinfo",),
        (r"incapsula", r"_incap_ses", r"visid_incap"),
    ),
    (
        "kasada",
        True,
        ("x-kpsdk-ct", "x-kpsdk-cd"),
        (r"kpsdk", r"kasada"),
    ),
    (
        "aws-waf",
        True,
        ("x-amzn-waf-action",),
        (r"awswafcaptcha", r"aws-waf-token"),
    ),
)

# Generic wall text, used only when no vendor matched.
_GENERIC_BLOCK_PATTERNS = (
    r"access denied",
    r"you (?:have been|are) blocked",
    r"bot detected",
    r"automated (?:access|traffic|requests)",
    r"unusual traffic",
    r"are you a (?:robot|human)",
    r"please enable javascript(?: and cookies)? to (?:continue|view)",
    r"request unsuccessful",
    r"security check",
)


def _marker_label(marker: Marker | str | None) -> str:
    if marker is None:
        return ""
    if isinstance(marker, str):
        return marker
    return f"{marker.selector}[text={marker.text!r}]" if marker.text else marker.selector


def _lower_headers(headers: dict[str, str] | None) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (headers or {}).items()}


def _retry_after(headers: dict[str, str]) -> float | None:
    raw = headers.get("retry-after")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        # HTTP-date form; we don't need the precise instant, just a sane pause.
        return 60.0


def identify_vendor(
    headers: dict[str, str], body_lower: str
) -> tuple[str | None, bool, str | None]:
    """Return (vendor, is_challenge, matched_signal)."""
    for vendor, challenge, header_keys, body_patterns in _VENDOR_SIGNATURES:
        for key in header_keys:
            if key in headers:
                return vendor, challenge, f"header:{key}"
        for pattern in body_patterns:
            if re.search(pattern, body_lower):
                return vendor, challenge, f"body:{pattern}"
    return None, False, None


def classify(
    status: int | None,
    headers: dict[str, str] | None,
    body: str,
    *,
    success_marker: Marker | str | None = None,
    empty_marker: Marker | str | None = None,
) -> Verdict:
    headers = _lower_headers(headers)
    body = body or ""
    body_lower = body.lower()
    body_size = len(body.strip())
    retry_after = _retry_after(headers)

    vendor, is_challenge, signal = identify_vendor(headers, body_lower)

    # A vendor fingerprint on an otherwise-successful page is normal (Cloudflare
    # fronts a huge share of the web). Only treat it as a block when the response
    # also failed or when the content we came for is absent.
    content_ok = marker_present(body, success_marker)

    # Before the empty check: a challenge page carrying the empty marker is a block.
    if status is not None and status in (401, 403, 429, 503):
        return Verdict(
            blocked=True,
            reason=f"http {status}" + (f" ({signal})" if signal else ""),
            vendor=vendor,
            challenge=is_challenge,
            retry_after=retry_after,
        )

    if marker_present(body, empty_marker) and not content_ok:
        return Verdict(
            blocked=False,
            reason="site reported zero results",
            vendor=vendor,
            empty=True,
        )

    if vendor and is_challenge and not content_ok:
        # A body fingerprint alone is weak - "turnstile" appears on ordinary pages.
        # Needs a stub body, a response header, or a configured marker that is absent.
        if (
            body_size < MIN_PLAUSIBLE_BODY
            or (signal is not None and signal.startswith("header:"))
            or success_marker
        ):
            return Verdict(
                blocked=True,
                reason=f"{vendor} challenge ({signal})",
                vendor=vendor,
                challenge=True,
                retry_after=retry_after,
            )

    if status is not None and status >= 400:
        return Verdict(
            blocked=True,
            reason=f"http {status}",
            vendor=vendor,
            retry_after=retry_after,
        )

    if content_ok:
        return Verdict(blocked=False, reason="content present", vendor=vendor)

    if body_size < MIN_PLAUSIBLE_BODY:
        return Verdict(
            blocked=True,
            reason=f"body implausibly short ({body_size} bytes)",
            vendor=vendor,
            challenge=is_challenge,
        )

    for pattern in _GENERIC_BLOCK_PATTERNS:
        if re.search(pattern, body_lower):
            return Verdict(
                blocked=True,
                reason=f"block text matched /{pattern}/",
                vendor=vendor,
                retry_after=retry_after,
            )

    if success_marker:
        # Served a real-looking page, but not the one we asked for. Could be a soft
        # block, could be a changed selector - either way, escalating is right.
        return Verdict(
            blocked=True,
            reason=f"success_marker {_marker_label(success_marker)!r} not found",
            vendor=vendor,
        )

    return Verdict(blocked=False, reason="no block signals", vendor=vendor)
