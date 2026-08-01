"""API for looking up a book."""

from __future__ import annotations

import fcntl
import logging
import random
import re
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from .config import (
    DEFAULT_IMPERSONATE,
    ConfigError,
    SiteConfig,
    load_config,
    render_url,
    resolve_config_path,
)
from .escalation import run as run_tiers
from .fetchers.base import FetchPlan
from .fetchers.browser import BrowserFetcher
from .fetchers.http import HttpFetcher
from .matching import DEFAULT_THRESHOLD, Match, best_match, rank, score_record
from .models import Annotator, ModelError, Researcher
from .parse import Record, extract_detail
from .profile import profile_dir
from .robots import allowed as robots_allowed
from .robots import impersonating_fetch
from .throttle import Throttle

log = logging.getLogger(__name__)

LOCK_FILENAME = "scrape.lock"

# Chromium writes these when it starts and removes them when it stops. A killed
# browser leaves them behind and every later run then refuses to open the profile.
SINGLETON_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket")


class LookupStatus(Enum):
    FOUND = "found"
    NO_MATCH = "no_match"
    DENIED = "denied"
    BLOCKED = "blocked"
    FETCH_ERROR = "fetch_error"


class LookupConfigError(Exception):
    """The session could not be built. Nothing was fetched."""


class ScrapeLocked(LookupConfigError):
    """Another session holds the scrape lock."""


@dataclass(frozen=True)
class LookupOptions:
    data_dir: Path
    site: str = "yakaboo"
    config: str | None = None
    config_dir: str = "config"
    force_tier: str | None = None
    threshold: float = DEFAULT_THRESHOLD
    annotate: bool = False
    research: bool = False
    proxy: str | None = None
    profile_dir: str | None = None
    screenshot: bool = False
    headed: bool = False
    fresh_profile: bool = False
    seed: int | None = None


@dataclass(frozen=True)
class LookupResult:
    status: LookupStatus
    record: Record | None = None
    reason: str = ""


def _slug(text: str) -> str:
    """A filename fragment that keeps a Cyrillic title readable."""
    return re.sub(r"[^\w.-]+", "-", text.strip()).strip("-")[:40] or "book"


def _first(value: object) -> str:
    """One value from a record field, which is a list when the spec says `many`."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)) and value:
        return str(value[0]).strip()
    return ""


def _detail_screenshot(path: str | None) -> str | None:
    """A separate file, so the detail page doesn't overwrite the search shot."""
    if not path:
        return None
    shot = Path(path)
    return str(shot.with_name(f"{shot.stem}_detail{shot.suffix}"))


def _memoized_robots_fetch(impersonate: str, proxy: str | None):
    """Fetch each robots.txt at most once per session.

    The cache never expires, which is why a session is scoped to one batch rather
    than to the process.
    """
    cache: dict[str, str | None] = {}

    def fetch(url: str) -> str | None:
        if url not in cache:
            cache[url] = impersonating_fetch(url, impersonate, proxy)
        return cache[url]

    return fetch


def _acquire_lock(state_dir: Path) -> object:
    """Take the exclusive scrape lock, or raise `ScrapeLocked`."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / LOCK_FILENAME
    handle = path.open("w", encoding="utf-8")
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise ScrapeLocked(
            f"another lookup is already running (lock held on {path})"
        ) from None
    log.debug("scrape lock acquired", extra={"path": str(path)})
    return handle


def _sweep_singletons(profile_path: Path) -> None:
    for name in SINGLETON_FILES:
        try:
            (profile_path / name).unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            log.warning("could not clear stale profile lock", extra={"file": name, "error": str(exc)})
        else:
            log.info("cleared stale profile lock", extra={"file": name})


class LookupSession:
    """Everything a batch of lookups shares, built once.

    One RNG feeds the whole session - both throttle jitter and `FetchPlan.rng`.
    Re-seeding per book would give every book an identical delay and typing
    rhythm, so `--seed` reproduces a batch, not an individual book.

    Not thread-safe: one session belongs to one thread.
    """

    def __init__(self, options: LookupOptions) -> None:
        self.options = options
        config_path = (
            Path(options.config) if options.config
            else resolve_config_path(options.site, options.config_dir)
        )
        try:
            self.site: SiteConfig = load_config(config_path)
        except ConfigError as exc:
            raise LookupConfigError(f"invalid config {config_path}: {exc}") from exc

        data_dir = Path(options.data_dir)
        self._rng = random.Random(options.seed)
        self._lock = _acquire_lock(data_dir / "state")

        try:
            self._build(options, data_dir, config_path)
        except BaseException:
            self.close()
            raise

    def _build(self, options: LookupOptions, data_dir: Path, config_path: Path) -> None:
        site = self.site

        log.debug(
            "config loaded",
            extra={
                "path": str(config_path),
                "base_url": site.base_url,
                "select": site.select,
                "detail_page": site.detail is not None,
                "respect_robots": site.respect_robots,
                "min_interval": site.throttle.min_interval_seconds,
            },
        )

        # Both are built before anything is fetched, so a missing key or prompt
        # costs nothing rather than surfacing after a whole batch has been scraped.
        self.annotator: Annotator | None = None
        if options.annotate:
            try:
                self.annotator = Annotator.from_env(options.config_dir)
            except ModelError as exc:
                raise LookupConfigError(f"cannot generate annotations: {exc}") from exc
            log.debug("annotation generation enabled", extra={"model": self.annotator.model})

        self.researcher: Researcher | None = None
        if options.research:
            try:
                self.researcher = Researcher.from_env(options.config_dir)
            except ModelError as exc:
                raise LookupConfigError(f"cannot research fields: {exc}") from exc
            log.debug(
                "field research enabled",
                extra={"model": self.researcher.model, "fields": ",".join(self.researcher.fields)},
            )

        impersonate = site.http.impersonate if site.http else DEFAULT_IMPERSONATE
        self._robots_fetch = _memoized_robots_fetch(impersonate, options.proxy)

        self._profile_path = (
            Path(options.profile_dir)
            if options.profile_dir
            else profile_dir(data_dir / "profiles", site.name, fresh=options.fresh_profile)
        )
        _sweep_singletons(self._profile_path)
        log.debug(
            "browser profile",
            extra={"path": str(self._profile_path), "fresh": options.fresh_profile},
        )

        self._screenshot_dir: Path | None = None
        if options.screenshot:
            self._screenshot_dir = data_dir / "screenshots"
            self._screenshot_dir.mkdir(parents=True, exist_ok=True)

        self._fetchers = []
        if options.force_tier in (None, "http") and site.http:
            self._fetchers.append(HttpFetcher())
        if options.force_tier in (None, "browser") and site.browser:
            self._fetchers.append(BrowserFetcher(headed=options.headed))
        if not self._fetchers:
            raise LookupConfigError(
                f"no usable tier for {site.name} with force_tier={options.force_tier}"
            )

        self._throttle = Throttle(
            data_dir / "state",
            min_interval=site.throttle.min_interval_seconds,
            jitter=site.throttle.jitter,
            rng=self._rng,
        )

    def close(self) -> None:
        lock = getattr(self, "_lock", None)
        if lock is not None:
            lock.close()
            self._lock = None

    def __enter__(self) -> LookupSession:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _screenshot_path(self, book: str, index: int) -> str | None:
        """Per book, not per site - otherwise a batch overwrites one file."""
        if self._screenshot_dir is None:
            return None
        return str(self._screenshot_dir / f"{self.site.name}-{index:03d}-{_slug(book)}.png")

    def lookup(self, book: str, author: str = "", index: int = 0) -> LookupResult:
        """One book: search, match, enrich, post-process."""
        site = self.site
        roles = site.roles
        options = self.options

        if site.respect_robots:
            probe_url = (
                render_url(site.http.url, book=book, author=author)
                if site.http
                else site.base_url
            )
            if not robots_allowed(probe_url, fetch=self._robots_fetch):
                log.error(
                    "robots.txt disallows this path; set respect_robots: false in the site "
                    "config to override deliberately",
                    extra={"url": probe_url},
                )
                return LookupResult(
                    LookupStatus.DENIED, reason="robots.txt disallows the search url"
                )
            log.debug("robots.txt allows the search url", extra={"url": probe_url})

        plan = FetchPlan(
            site=site,
            book=book,
            author=author,
            proxy=options.proxy,
            profile_path=str(self._profile_path),
            screenshot_path=self._screenshot_path(book, index),
            rng=self._rng,
        )

        log.info(
            "lookup starting",
            extra={
                "site": site.name,
                "book": book,
                "author": author or None,
                "tiers": [f.name for f in self._fetchers],
            },
        )

        outcome = run_tiers(site, self._fetchers, plan, self._throttle)

        if not outcome.succeeded:
            verdict = outcome.verdict
            reason = verdict.reason if verdict else "no tier produced a response"
            log.error(
                "blocked at every tier",
                extra={"vendor": verdict.vendor if verdict else None, "reason": reason},
            )
            for attempt in outcome.attempts:
                log.debug(
                    "attempt",
                    extra={
                        "tier": attempt.tier,
                        "error": attempt.error,
                        "reason": attempt.verdict.reason if attempt.verdict else None,
                    },
                )
            if all(a.verdict is None for a in outcome.attempts):
                return LookupResult(LookupStatus.FETCH_ERROR, reason=reason)
            return LookupResult(LookupStatus.BLOCKED, reason=reason)

        tier_used = outcome.result.tier if outcome.result else None

        if outcome.empty or not outcome.records:
            reason = "site reported zero results" if outcome.empty else "no records extracted"
            log.info(
                "no results",
                extra={"book": book, "author": author or None, "tier": tier_used, "reason": reason},
            )
            return LookupResult(LookupStatus.NO_MATCH, reason=reason)

        log.info("search returned results", extra={"count": len(outcome.records), "tier": tier_used})

        # Log keys stay literal: a field named after a LogRecord attribute would
        # make `extra` raise.
        for candidate in rank(outcome.records, book, author, roles=roles)[:10]:
            log.debug(
                "candidate",
                extra={
                    "score": round(candidate.score, 3),
                    "title": candidate.record.get(roles.title),
                    "author": candidate.record.get(roles.author),
                    "url": candidate.record.get(roles.url),
                },
            )

        if site.select == "first":
            # The site already ranked these; the threshold still applies.
            record = outcome.records[0]
            score = score_record(record, book, author, roles=roles)
            match = Match(record=record, score=score) if score >= options.threshold else None
        else:
            match = best_match(
                outcome.records, book, author, threshold=options.threshold, roles=roles
            )

        if match is None:
            log.info(
                "no candidate cleared the match threshold",
                extra={
                    "book": book,
                    "author": author or None,
                    "tier": tier_used,
                    "candidates": len(outcome.records),
                    "threshold": options.threshold,
                },
            )
            return LookupResult(
                LookupStatus.NO_MATCH,
                reason=f"no candidate cleared the {options.threshold} threshold",
            )

        # Additive only: a failed detail fetch leaves the search-card record intact.
        record = match.record
        detail_ok: bool | None = None
        if site.detail is not None:
            enriched = self._fetch_detail(plan, record)
            detail_ok = enriched is not None
            record = _merge_detail(record, enriched)

        log.info(
            "match found",
            extra={
                "title": record.get(roles.title),
                "author": record.get(roles.author),
                "score": round(match.score, 3),
                "tier": tier_used,
                "detail": detail_ok,
            },
        )
        # the whole record, one field per line
        for field_name, value in record.items():
            log.debug("field", extra={"field": field_name, "value": "" if value is None else value})

        return LookupResult(LookupStatus.FOUND, record=self._post_process(record, book, author))

    def _post_process(self, record: Record, book: str, author: str) -> Record:
        roles = self.site.roles
        title = _first(record.get(roles.title)) or book
        writer = _first(record.get(roles.author)) or author

        # "annotation"/"annotation_source" are output columns, not site fields;
        # roles.annotation is the scraped one.
        model_annotated = False
        if self.annotator is not None:
            annotation = self.annotator.annotate(title, writer)
            if annotation:
                record = {**record, "annotation": annotation}
                model_annotated = True
            # else: annotate() logged why; the scraped text stands

        # a scraped annotation is the site's own text and gets credited
        scraped = roles.annotation
        if scraped and record.get(scraped) and not model_annotated:
            record = {**record, "annotation_source": self.site.base_url}

        if self.researcher is not None:
            found = self.researcher.research(title, writer)
            if found:
                record = {**record, **found}
            # else: research() logged which fields it could not confirm

        return record

    def _fetch_detail(self, plan: FetchPlan, record: Record) -> Record | None:
        """Follow the matched record's URL and extract the detail fields.

        Returns None on any failure: the search card is already a usable answer, so
        a blocked or malformed product page must not cost the caller a book.
        """
        site = self.site
        detail = site.detail
        url = record.get(site.roles.url)
        if not isinstance(url, str) or not url:
            log.info("skipping detail fetch", extra={"reason": "matched record has no url"})
            return None

        if site.respect_robots and not robots_allowed(url, fetch=self._robots_fetch):
            log.info("skipping detail fetch", extra={"reason": "robots.txt", "url": url})
            return None

        log.info("fetching detail page", extra={"url": url})

        # Same fetcher list and throttle: the detail fetch restarts at the cheap tier
        # and is spaced, not burst on top of the search.
        detail_plan = replace(
            plan,
            url_override=url,
            skip_steps=True,
            screenshot_path=_detail_screenshot(plan.screenshot_path),
        )

        try:
            outcome = run_tiers(
                site,
                self._fetchers,
                detail_plan,
                self._throttle,
                success_marker=detail.success_marker,
                # A product page has no "zero results" state to detect.
                empty_marker=None,
                extract=False,
            )
        except Exception as exc:
            log.warning("detail fetch failed", extra={"url": url, "error": str(exc)})
            return None

        if not outcome.succeeded or outcome.result is None:
            log.warning(
                "detail page unavailable",
                extra={
                    "url": url,
                    "reason": outcome.verdict.reason if outcome.verdict else "no tier responded",
                },
            )
            return None

        try:
            return extract_detail(outcome.result.html, detail, site.base_url) or None
        except Exception as exc:
            log.warning("detail parse failed", extra={"url": url, "error": str(exc)})
            return None


def _merge_detail(card: Record, detail: Record | None) -> Record:
    """Detail values win where present; a missing one never erases a card value."""
    merged = dict(card)
    for key, value in (detail or {}).items():
        if value is None:
            continue
        previous = merged.get(key)
        if previous is None:
            log.debug("detail added field", extra={"field": key, "value": value})
        elif previous != value:
            log.debug("detail replaced field", extra={"field": key, "was": previous, "now": value})
        merged[key] = value
    return merged
