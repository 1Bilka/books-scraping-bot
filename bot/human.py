"""Behavioural jitter: typing cadence, curved mouse paths, easing scrolls, dwell.

All randomness draws from an injected Random, so `--seed` reproduces a run.
A curved mouse path that cannot be performed (headless quirk, element off-screen)
falls back to a direct action rather than failing the run.
"""

from __future__ import annotations

import logging
import random
import time

log = logging.getLogger(__name__)

# Rough human typing envelope, in seconds per character.
_KEY_MIN, _KEY_MAX = 0.06, 0.18
# Occasional pause, as if thinking or glancing at the screen.
_WORD_PAUSE_CHANCE = 0.18
_WORD_PAUSE_MIN, _WORD_PAUSE_MAX = 0.15, 0.45


class Human:
    def __init__(self, rng: random.Random | None = None) -> None:
        self.rng = rng or random.Random()

    # -- timing ---------------------------------------------------------------

    def dwell(self, low: float = 0.4, high: float = 1.6) -> float:
        """Think-time. Log-normal-ish: mostly short, occasionally much longer."""
        base = self.rng.uniform(low, high)
        if self.rng.random() < 0.15:
            base *= self.rng.uniform(1.5, 2.5)
        time.sleep(base)
        return base

    def key_delay(self, char: str) -> float:
        delay = self.rng.uniform(_KEY_MIN, _KEY_MAX)
        if char == " " and self.rng.random() < _WORD_PAUSE_CHANCE:
            delay += self.rng.uniform(_WORD_PAUSE_MIN, _WORD_PAUSE_MAX)
        return delay

    # -- interaction ----------------------------------------------------------

    def type_into(self, element, text: str, clear: bool = True) -> None:
        if clear:
            try:
                element.clear()
            except Exception:
                pass
        for char in text:
            element.send_keys(char)
            time.sleep(self.key_delay(char))

    def move_to(self, driver, element) -> bool:
        """Approach an element along a curved path with a small overshoot.

        Selenium can't report the current pointer position, so the path is traced
        as offsets relative to the element centre, converging on it.
        """
        try:
            from selenium.webdriver.common.action_chains import ActionChains

            size = element.size or {}
            width = max(int(size.get("width", 20)), 8)
            height = max(int(size.get("height", 20)), 8)

            # Start well outside the element, ease in over a handful of points.
            start_x = self.rng.randint(-4 * width, 4 * width)
            start_y = self.rng.randint(-4 * height, 4 * height)
            steps = self.rng.randint(5, 9)

            actions = ActionChains(driver)
            for i in range(1, steps + 1):
                t = i / steps
                ease = 1 - (1 - t) ** 3  # cubic ease-out, fast then settling
                # Perpendicular wobble, decaying as we close in.
                sway = int((1 - ease) * self.rng.uniform(-0.4, 0.4) * width)
                x = int(start_x * (1 - ease)) + sway
                y = int(start_y * (1 - ease))
                actions.move_to_element_with_offset(element, x, y)
                actions.pause(self.rng.uniform(0.01, 0.05))

            # Overshoot slightly, then correct -- humans rarely land dead centre.
            actions.move_to_element_with_offset(
                element, self.rng.randint(1, 3), self.rng.randint(1, 3)
            )
            actions.pause(self.rng.uniform(0.03, 0.09))
            actions.move_to_element(element)
            actions.perform()
            return True
        except Exception as exc:
            log.debug(
                "curved pointer path unavailable, using direct interaction",
                extra={"error": str(exc)},
            )
            return False

    def click(self, driver, element) -> None:
        self.move_to(driver, element)
        time.sleep(self.rng.uniform(0.05, 0.2))
        element.click()

    def scroll(self, driver, amount: int | None = None) -> None:
        """Scroll in eased, variable-sized steps rather than one jump."""
        total = amount if amount is not None else self.rng.randint(300, 900)
        remaining = total
        while abs(remaining) > 20:
            step = int(remaining * self.rng.uniform(0.25, 0.5))
            if step == 0:
                break
            try:
                driver.execute_script("window.scrollBy(0, arguments[0]);", step)
            except Exception:
                return
            remaining -= step
            time.sleep(self.rng.uniform(0.08, 0.25))
