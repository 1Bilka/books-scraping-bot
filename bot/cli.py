"""Command line entry point.

A found book is appended to a CSV file (`data/results/books.csv` by default);
stdout carries the run log and nothing else.

Exit codes are meaningful so this composes in shell pipelines:
  0 found · 1 no match · 2 config/usage · 3 blocked at every tier · 4 fetch error

Blocking gets its own code because it means the harness needs tuning, where 1 just
means the book isn't there.
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import sys
from pathlib import Path

from dotenv import load_dotenv

from . import __version__
from .config import (
    BrowserTier,
    ConfigError,
    FieldSpec,
    HttpTier,
    ResultsSpec,
    Roles,
    SiteConfig,
)
from .detect import classify
from .fetchers.base import FetchError, FetchPlan
from .fetchers.browser import BrowserFetcher
from .fetchers.http import HttpFetcher
from .logging_setup import setup_logging
from .lookup import LookupConfigError, LookupOptions, LookupSession, LookupStatus
from .matching import DEFAULT_THRESHOLD
from .profile import profile_dir
from .results import append_row, default_path

log = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_NO_MATCH = 1
EXIT_USAGE = 2
EXIT_BLOCKED = 3
EXIT_FETCH_ERROR = 4

LOG_LEVELS = ("debug", "info", "warning", "error")

EXIT_FOR_STATUS = {
    LookupStatus.FOUND: EXIT_OK,
    LookupStatus.NO_MATCH: EXIT_NO_MATCH,
    LookupStatus.DENIED: EXIT_USAGE,
    LookupStatus.BLOCKED: EXIT_BLOCKED,
    LookupStatus.FETCH_ERROR: EXIT_FETCH_ERROR,
}

def _add_global_flags(parser: argparse.ArgumentParser, suppress: bool) -> None:
    def default(value):
        return argparse.SUPPRESS if suppress else value

    parser.add_argument(
        "--log-level",
        choices=LOG_LEVELS,
        default=default(os.environ.get("LOG_LEVEL") or "info"),
        help="debug, info, warning, error",
    )
    parser.add_argument("--seed", type=int, default=default(None), help="seed the jitter RNG for reproducible runs")
    parser.add_argument(
        "--proxy",
        default=default(os.environ.get("PROXY_URL")),
        help="host:port or user:pass@host:port",
    )
    parser.add_argument(
        "--data-dir",
        default=default(os.environ.get("BOOKBOT_DATA_DIR") or "data"),
        help="where profiles and throttle state live",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bot",
        description="Tiered scraping harness: cheap HTTP first, stealth browser on block.",
    )
    parser.add_argument("--version", action="version", version=f"bot {__version__}")

    # Global flags are accepted on either side of the subcommand. The top-level
    # copies carry the real defaults; the subcommand copies use SUPPRESS so that
    # an unsupplied flag after the subcommand doesn't clobber one supplied before
    # it - argparse writes subparser defaults into the same namespace otherwise.
    _add_global_flags(parser, suppress=False)
    shared = argparse.ArgumentParser(add_help=False)
    _add_global_flags(shared, suppress=True)

    sub = parser.add_subparsers(dest="command", required=True)

    lookup = sub.add_parser("lookup", parents=[shared], help="look up a book by name and author")
    lookup.add_argument("--book", required=True, help="book title")
    lookup.add_argument("--author", default="", help="author name (optional but improves matching)")
    lookup.add_argument("--site", default="yakaboo", help="config/<site>.yaml")
    lookup.add_argument("--config", help="explicit path to a site YAML, overrides --site")
    lookup.add_argument("--config-dir", default="config")
    lookup.add_argument("--force-tier", choices=("http", "browser"), help="skip escalation, use only this tier")
    lookup.add_argument("--fresh-profile", action="store_true", help="discard the stored browser profile first")
    lookup.add_argument("--profile-dir", help="override the browser profile location")
    lookup.add_argument("--screenshot", action="store_true", help="save a screenshot from the browser tier")
    lookup.add_argument("--headed", action="store_true", help="real display instead of Xvfb (local debugging)")
    lookup.add_argument(
        "--threshold", type=float, default=DEFAULT_THRESHOLD, help="minimum match score to accept"
    )
    lookup.add_argument("--results-file", help="csv to append to (default: <data-dir>/results/books.csv)")
    lookup.add_argument("--annotate", action="store_true", help="generate a fresh annotation with a model")
    lookup.add_argument("--research", action="store_true", help="look up additional fields with a search-capable model")

    diagnose = sub.add_parser(
        "diagnose",
        parents=[shared],
        help="probe a URL with every tier and report what blocks you",
    )
    diagnose.add_argument("--url", required=True)
    diagnose.add_argument("--screenshot", action="store_true")
    diagnose.add_argument("--headed", action="store_true")

    # No flags of its own: a deployed service is configured by its environment,
    # not by the command line it happens to have been started with.
    sub.add_parser(
        "telegram",
        parents=[shared],
        help="run the telegram bot (long-running; configured by TELEGRAM_* in the environment)",
    )

    return parser


def _cmd_lookup(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    results_file = Path(args.results_file) if args.results_file else default_path(data_dir)

    options = LookupOptions(
        data_dir=data_dir,
        site=args.site,
        config=args.config,
        config_dir=args.config_dir,
        force_tier=args.force_tier,
        threshold=args.threshold,
        annotate=args.annotate,
        research=args.research,
        proxy=args.proxy,
        profile_dir=args.profile_dir,
        screenshot=args.screenshot,
        headed=args.headed,
        fresh_profile=args.fresh_profile,
        seed=args.seed,
    )

    try:
        session = LookupSession(options)
    except LookupConfigError as exc:
        log.error("cannot start lookup", extra={"error": str(exc)})
        return EXIT_USAGE

    log.debug("results file", extra={"path": str(results_file)})

    with session:
        result = session.lookup(args.book, args.author)

    if result.record is None:
        return EXIT_FOR_STATUS[result.status]

    try:
        append_row(result.record, results_file)
    except OSError as exc:
        # The book was found but the caller has no way to read it,
        # so this is not a success no matter what the lookup itself did.
        log.error("could not write the result row", extra={"path": str(results_file), "error": str(exc)})
        return EXIT_FETCH_ERROR

    log.info("saved result row", extra={"path": str(results_file)})
    return EXIT_OK


def _cmd_telegram(args: argparse.Namespace) -> int:
    from .tg.app import run
    from .tg.config import TelegramConfigError

    try:
        run(data_dir=Path(args.data_dir), proxy=args.proxy)
    except TelegramConfigError as exc:
        log.error("cannot start the bot", extra={"error": str(exc)})
        return EXIT_USAGE
    return EXIT_OK


def _diagnostic_site(url: str) -> SiteConfig:
    """A throwaway config so the normal machinery can probe an arbitrary URL."""
    return SiteConfig(
        name="diagnose",
        base_url=url,
        results=ResultsSpec(item="title", fields={"title": FieldSpec(selector="title", optional=True)}),
        # diagnose never scores or follows a link; a role just has to name a field.
        roles=Roles(title="title", author="title", url="title"),
        http=HttpTier(url=url),
        browser=BrowserTier(start_url=url),
        # A single manual probe of a diagnostic endpoint is not crawling.
        respect_robots=False,
    )


def _cmd_diagnose(args: argparse.Namespace) -> int:
    site = _diagnostic_site(args.url)
    data_dir = Path(args.data_dir)
    rng = random.Random(args.seed)

    screenshot_path = None
    if args.screenshot:
        shots = data_dir / "screenshots"
        shots.mkdir(parents=True, exist_ok=True)
        name = "".join(ch if ch.isalnum() else "_" for ch in args.url)[:60]
        screenshot_path = str(shots / f"diagnose_{name}.png")

    plan = FetchPlan(
        site=site,
        book="",
        author="",
        proxy=args.proxy,
        profile_path=str(profile_dir(data_dir / "profiles", "diagnose")),
        screenshot_path=screenshot_path,
        url_override=args.url,
        rng=rng,
    )

    log.info("diagnosing", extra={"url": args.url})

    report = []
    # Unlike lookup, every tier runs regardless of earlier success - the point is
    # a full picture of which tiers this target tolerates.
    for fetcher in (HttpFetcher(), BrowserFetcher(headed=args.headed)):
        try:
            result = fetcher.fetch(plan)
        except FetchError as exc:
            log.warning("tier errored", extra={"tier": fetcher.name, "error": str(exc)})
            report.append({"tier": fetcher.name, "ok": False, "error": str(exc)})
            continue

        verdict = classify(result.status, result.headers, result.html)
        entry = {
            "tier": fetcher.name,
            "ok": not verdict.blocked,
            "status": result.status,
            "bytes": len(result.html),
            "elapsed_ms": round(result.elapsed_ms),
            "final_url": result.url,
            **verdict.as_log(),
        }
        report.append(entry)
        log.info("tier probed", extra=entry)

    usable = [entry["tier"] for entry in report if entry.get("ok")]
    log.info(
        "diagnosis complete",
        extra={
            "url": args.url,
            "vendor": next((e.get("vendor") for e in report if e.get("vendor")), None),
            "usable_tiers": ",".join(usable) if usable else "none",
        },
    )
    return EXIT_OK if usable else EXIT_BLOCKED


def main(argv: list[str] | None = None) -> int:
    # Before the parser, whose defaults read the environment. Real variables win,
    # so this is a no-op under compose.
    load_dotenv()

    args = _build_parser().parse_args(argv)
    setup_logging(args.log_level)

    try:
        if args.command == "lookup":
            return _cmd_lookup(args)
        if args.command == "diagnose":
            return _cmd_diagnose(args)
        return _cmd_telegram(args)
    except KeyboardInterrupt:
        log.warning("interrupted")
        return EXIT_FETCH_ERROR
    except ConfigError as exc:
        log.error("config error", extra={"error": str(exc)})
        return EXIT_USAGE
    except Exception as exc:
        log.exception("unhandled failure", extra={"error": str(exc)})
        return EXIT_FETCH_ERROR


if __name__ == "__main__":
    sys.exit(main())
