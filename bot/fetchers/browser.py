"""Tier 2: SeleniumBase UC/CDP Mode - a real browser that tries not to look like one.

Headful under Xvfb, not headless: headless Chrome is itself a detection signal.
A persistent user_data_dir makes this a returning visitor, which clears more
challenges than any fingerprint patch. `uc_open_with_reconnect` disconnects the
webdriver during page load, so the automation surface is absent when the page's
detection script runs.
"""

from __future__ import annotations

import logging
import os
import time

from ..config import DEFAULT_RECONNECT_TIME, KEYS, BrowserTier, Step, render, render_url
from ..human import Human
from .base import FetchError, FetchPlan, FetchResult

log = logging.getLogger(__name__)


def _steps_for(tier: BrowserTier | None, plan: FetchPlan) -> tuple[Step, ...]:
    """Which scripted steps to run, if any."""
    return () if tier is None or plan.skip_steps else tier.steps


def _resolve_key(name: str):
    from selenium.webdriver.common.keys import Keys

    attr = KEYS.get(name.strip().upper())
    if attr is None:
        raise FetchError(f"unknown key {name!r}")
    return getattr(Keys, attr)


def _in_container() -> bool:
    return os.path.exists("/.dockerenv") or os.environ.get("BOOKBOT_IN_CONTAINER") == "1"


def _chromium_args() -> str:
    """Extra Chromium flags, comma-separated as SeleniumBase expects.

    --no-sandbox is itself a faint detection signal, so it is applied only inside a
    container, where Chromium's sandbox cannot start anyway.
    """
    if not _in_container():
        return ""
    return "--no-sandbox,--disable-dev-shm-usage"


def _normalize_proxy(proxy: str | None) -> str | None:
    """SeleniumBase wants host:port or user:pass@host:port, without a scheme."""
    if not proxy:
        return None
    for scheme in ("http://", "https://", "socks5://", "socks4://"):
        if proxy.startswith(scheme):
            return proxy[len(scheme) :]
    return proxy


class BrowserFetcher:
    name = "browser"

    def __init__(self, headed: bool = False) -> None:
        # headed=True is for local debugging on a machine with a real display;
        # in Docker always use the Xvfb virtual display instead.
        self.headed = headed

    # -- step execution -------------------------------------------------------

    def _run_step(self, sb, step: Step, plan: FetchPlan, human: Human) -> None:
        site = plan.site
        timeout = site.wait_timeout
        log.debug("browser step", extra={"action": step.action, "selector": step.selector})

        if step.action == "goto":
            url = render_url(step.url or "", book=plan.book, author=plan.author)
            sb.uc_open_with_reconnect(url, reconnect_time=site.browser.reconnect_time)

        elif step.action == "wait_for":
            sb.wait_for_element_present(step.selector, timeout=timeout)

        elif step.action == "wait_for_any":
            self._wait_for_any(sb, step.selectors, timeout)

        elif step.action == "type_human":
            value = render(step.value or "", book=plan.book, author=plan.author)
            sb.wait_for_element_visible(step.selector, timeout=timeout)
            element = sb.find_element(step.selector)
            human.click(sb.driver, element)
            human.type_into(element, value)

        elif step.action == "type":
            value = render(step.value or "", book=plan.book, author=plan.author)
            sb.type(step.selector, value)

        elif step.action == "click":
            sb.wait_for_element_visible(step.selector, timeout=timeout)
            human.click(sb.driver, sb.find_element(step.selector))

        elif step.action == "press":
            key = _resolve_key(step.key or "")
            if step.selector:
                sb.find_element(step.selector).send_keys(key)
            else:
                # Natural reading of "press Enter": send it wherever focus already is.
                sb.driver.switch_to.active_element.send_keys(key)

        elif step.action == "scroll":
            human.scroll(sb.driver, step.amount)

        elif step.action == "sleep":
            if step.seconds is not None:
                time.sleep(float(step.seconds))
            else:
                human.dwell()

        else:  # pragma: no cover - config validation rejects these first
            raise FetchError(f"unhandled action {step.action!r}")

    def _wait_for_any(self, sb, selectors: tuple[str, ...], timeout: float) -> str | None:
        """Settle as soon as any one selector appears.

        Essential for search flows: results and the no-results message are both
        valid landing states, and waiting only for results would burn the full
        timeout on every legitimate empty search.
        """
        deadline = time.time() + timeout
        bad: set[str] = set()
        while time.time() < deadline:
            for selector in selectors:
                try:
                    if sb.is_element_present(selector):
                        return selector
                except Exception:
                    if selector not in bad:
                        bad.add(selector)
                        log.warning("bad selector", extra={"selector": selector})
                    continue
            time.sleep(0.25)
        log.warning("wait_for_any timed out", extra={"selectors": list(selectors)})
        return None

    # -- driver lifecycle -----------------------------------------------------

    def fetch(self, plan: FetchPlan) -> FetchResult:
        tier: BrowserTier | None = plan.site.browser
        if tier is None and not plan.url_override:
            raise FetchError("site config defines no 'browser' tier")

        try:
            from seleniumbase import SB
        except ImportError as exc:  # pragma: no cover - environment problem
            raise FetchError(f"seleniumbase is not installed: {exc}") from exc

        started = time.perf_counter()
        try:
            human = Human(plan.rng)
            start_url = (
                plan.url_override
                if plan.url_override
                else render_url(tier.start_url, book=plan.book, author=plan.author)
            )

            log.debug(
                "browser opening",
                extra={
                    "url": start_url,
                    "profile": plan.profile_path,
                    "headed": self.headed,
                    "proxied": bool(plan.proxy),
                },
            )

            # Debian's package is `chromium`, not `google-chrome`; point SeleniumBase
            # at it explicitly rather than relying on name detection.
            binary_location = os.environ.get("CHROME_BIN") or None

            with SB(
                uc=True,
                headed=self.headed,
                xvfb=not self.headed,
                user_data_dir=plan.profile_path,
                proxy=_normalize_proxy(plan.proxy),
                binary_location=binary_location,
                # Chromium's own sandbox needs user namespaces that containers
                # normally withhold. Only relax it when we're actually in one.
                chromium_arg=_chromium_args(),
                ad_block=True,
            ) as sb:
                reconnect = tier.reconnect_time if tier else DEFAULT_RECONNECT_TIME
                sb.uc_open_with_reconnect(start_url, reconnect_time=reconnect)

                if tier and tier.solve_captcha:
                    try:
                        sb.uc_gui_click_captcha()
                        log.info("attempted captcha click")
                    except Exception as exc:
                        log.debug("captcha click unavailable", extra={"error": str(exc)})

                human.dwell(0.3, 1.0)

                for step in _steps_for(tier, plan):
                    self._run_step(sb, step, plan, human)

                html = sb.get_page_source()
                final_url = sb.get_current_url()

                if plan.screenshot_path:
                    try:
                        sb.save_screenshot(plan.screenshot_path)
                        log.info("saved screenshot", extra={"path": plan.screenshot_path})
                    except Exception as exc:
                        log.warning("screenshot failed", extra={"error": str(exc)})
        except FetchError:
            raise
        except SystemExit as exc:
            # SeleniumBase's GUI stack calls sys.exit() on a missing dependency, and
            # SystemExit is not an Exception - unhandled it exits the process with 1,
            # which the CLI means as "no match".
            raise FetchError(f"browser tier exited: {exc}") from exc
        except Exception as exc:
            raise FetchError(f"browser tier failed: {exc}") from exc

        elapsed_ms = (time.perf_counter() - started) * 1000
        # A real browser gives us no status code or headers; detect.py is built to
        # classify on body content alone when those are absent.
        return FetchResult(
            tier=self.name,
            html=html or "",
            url=final_url,
            status=None,
            headers={},
            elapsed_ms=elapsed_ms,
        )
