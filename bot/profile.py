"""Persistent browser profiles.

Cookies and localStorage carried across runs make this a returning visitor, which
clears more challenges than any single fingerprint patch.
"""

from __future__ import annotations

import logging
import shutil
from pathlib import Path

log = logging.getLogger(__name__)


def profile_dir(base: str | Path, site: str, fresh: bool = False) -> Path:
    path = Path(base) / site
    if fresh and path.exists():
        shutil.rmtree(path, ignore_errors=True)
        log.info("discarded browser profile", extra={"site": site})
    path.mkdir(parents=True, exist_ok=True)
    return path
