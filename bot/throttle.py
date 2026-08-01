"""Per-host rate limiting that survives process exit.

This is a one-shot CLI container: an in-memory limiter would reset on every
invocation and enforce nothing at all. State goes to disk so that back-to-back
`docker compose run` calls still respect the interval.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger(__name__)


def host_of(url: str) -> str:
    return urlparse(url).netloc.lower() or "unknown"


class Throttle:
    def __init__(
        self,
        state_dir: str | Path,
        min_interval: float = 5.0,
        jitter: float = 0.4,
        rng: random.Random | None = None,
    ) -> None:
        self.state_dir = Path(state_dir)
        self.min_interval = max(0.0, min_interval)
        self.jitter = max(0.0, jitter)
        self.rng = rng or random.Random()

    def _path(self, host: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in "-." else "_" for ch in host)
        return self.state_dir / f"{safe}.json"

    def _last_seen(self, host: str) -> float:
        path = self._path(host)
        try:
            return float(json.loads(path.read_text(encoding="utf-8"))["last_request"])
        except (OSError, ValueError, KeyError, TypeError):
            return 0.0

    def _record(self, host: str, when: float) -> None:
        path = self._path(host)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"last_request": when, "host": host}), encoding="utf-8")
            os.replace(tmp, path)  # atomic, so a killed run can't leave a torn file
        except OSError as exc:
            log.warning(
                "could not persist throttle state",
                extra={"host": host, "error": str(exc)},
            )

    def delay_for(self, host: str, now: float | None = None) -> float:
        """Seconds to wait before the next request. Pure -- does not sleep."""
        if self.min_interval <= 0:
            return 0.0
        now = time.time() if now is None else now
        elapsed = now - self._last_seen(host)
        target = self.min_interval * (1.0 + self.rng.uniform(0.0, self.jitter))
        return max(0.0, target - elapsed)

    def wait(self, url: str) -> float:
        host = host_of(url)
        delay = self.delay_for(host)
        if delay > 0:
            log.info("throttling", extra={"host": host, "seconds": round(delay, 2)})
            time.sleep(delay)
        else:
            log.debug("no throttle delay needed", extra={"host": host})
        self._record(host, time.time())
        return delay

    def penalize(self, url: str, retry_after: float) -> None:
        """Push the next allowed request out past a server-supplied Retry-After."""
        host = host_of(url)
        # A future timestamp: delay_for subtracts min_interval back out, so the next
        # wait lands at retry_after plus the usual jitter.
        self._record(host, time.time() + max(0.0, retry_after) - self.min_interval)
        log.info("honoring retry-after", extra={"host": host, "seconds": retry_after})
