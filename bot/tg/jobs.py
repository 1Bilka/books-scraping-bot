"""The job queue and its single worker.

One consumer coroutine feeding one worker thread. Scraping has to stay serial: the
throttle state file and the Chromium profile are per-host singletons that two
lookups in flight would race.

The queue is in memory, so a restart loses whatever is queued or running. Each
book is appended as it lands, so the partial CSV survives on the volume.
"""

from __future__ import annotations

import asyncio
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Awaitable, Callable

from ..lookup import LookupConfigError, LookupOptions, LookupSession, LookupStatus
from ..models.research import FIELDS as RESEARCH_FIELDS
from ..results import append_row
from .parse import BookRequest

log = logging.getLogger(__name__)

# How many consecutive found books may come back with nothing from the model
# before the user is told.
DEGRADED_AFTER = 3

JOB_CSV_MAX_AGE_DAYS = 7


@dataclass
class Progress:
    total: int
    done: int = 0
    found: int = 0
    no_match: int = 0
    failed: int = 0
    current: str = ""
    started_at: float = field(default_factory=time.monotonic)

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started_at

    @property
    def eta(self) -> float | None:
        """Seconds left, once at least one book has set the pace."""
        if not self.done or self.done >= self.total:
            return None
        return self.elapsed / self.done * (self.total - self.done)


@dataclass
class Job:
    id: str
    chat_id: int
    user_id: int
    books: list[BookRequest]
    annotate: bool
    research: bool
    cancelled: bool = False


@dataclass
class JobOutcome:
    progress: Progress
    csv_path: Path | None = None
    failures: list[tuple[BookRequest, str]] = field(default_factory=list)
    error: str = ""
    cancelled: bool = False
    degraded: bool = False


def prune_job_files(jobs_dir: Path, max_age_days: int = JOB_CSV_MAX_AGE_DAYS) -> int:
    """Drop old per-job CSVs so the data volume does not grow without bound."""
    cutoff = time.time() - max_age_days * 86400
    removed = 0
    for path in sorted(jobs_dir.glob("*.csv")):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError as exc:
            log.warning("could not prune job csv", extra={"path": str(path), "error": str(exc)})
    if removed:
        log.info("pruned old job results", extra={"count": removed, "dir": str(jobs_dir)})
    return removed


def _enriched(record: dict, job: Job) -> bool:
    """Did the model actually contribute anything to this record?"""
    if job.research and any(record.get(name) for name in RESEARCH_FIELDS):
        return True
    # `annotation_source` is set only when the *scraped* text stood, so its
    # absence next to an annotation means the model wrote one.
    return bool(job.annotate and record.get("annotation") and not record.get("annotation_source"))


class Worker:
    """Runs one job at a time, reporting as it goes."""

    def __init__(
        self,
        options: LookupOptions,
        jobs_dir: Path,
        on_progress: Callable[[Job, Progress], Awaitable[None]],
        on_finished: Callable[[Job, JobOutcome], Awaitable[None]],
    ) -> None:
        self._options = options
        self._jobs_dir = jobs_dir
        self._on_progress = on_progress
        self._on_finished = on_finished
        self._queue: asyncio.Queue[Job | None] = asyncio.Queue()
        self._pending: list[Job] = []
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="scrape")
        self._shutdown = asyncio.Event()
        self.current: Job | None = None

    # --- queue -------------------------------------------------------------

    def submit(self, job: Job) -> int:
        """Enqueue a job and return how many are ahead of it."""
        ahead = len(self._pending) + (1 if self.current is not None else 0)
        self._pending.append(job)
        self._queue.put_nowait(job)
        log.info(
            "job queued",
            extra={"job": job.id, "chat": job.chat_id, "books": len(job.books), "ahead": ahead},
        )
        return ahead

    def job_for(self, user_id: int) -> Job | None:
        if self.current is not None and self.current.user_id == user_id:
            return self.current
        return next((job for job in self._pending if job.user_id == user_id), None)

    def depth(self) -> int:
        return len(self._pending) + (1 if self.current is not None else 0)

    def cancel(self, user_id: int) -> Job | None:
        """Cancel this user's job. A running one stops after the current book."""
        job = self.job_for(user_id)
        if job is None:
            return None
        job.cancelled = True
        log.info("job cancelled", extra={"job": job.id, "user": user_id})
        return job

    def stop(self) -> None:
        self._shutdown.set()
        self._queue.put_nowait(None)

    # --- worker ------------------------------------------------------------

    async def run(self) -> None:
        try:
            while not self._shutdown.is_set():
                job = await self._queue.get()
                if job is None:
                    break
                # By identity: two users can queue the same books, and a
                # dataclass compares equal on its fields.
                self._pending = [other for other in self._pending if other is not job]
                if job.cancelled:
                    continue
                self.current = job
                try:
                    await self._run_job(job)
                except Exception as exc:
                    log.exception("job failed", extra={"job": job.id, "error": str(exc)})
                finally:
                    self.current = None
        finally:
            log.info("worker stopped")
            self._executor.shutdown(wait=False, cancel_futures=True)

    async def _run_job(self, job: Job) -> None:
        loop = asyncio.get_running_loop()
        progress = Progress(total=len(job.books))
        outcome = JobOutcome(progress=progress)
        options = replace(self._options, annotate=job.annotate, research=job.research)

        log.info(
            "job starting",
            extra={
                "job": job.id,
                "books": len(job.books),
                "annotate": job.annotate,
                "research": job.research,
            },
        )

        try:
            session = await loop.run_in_executor(self._executor, LookupSession, options)
        except LookupConfigError as exc:
            log.error("cannot start job", extra={"job": job.id, "error": str(exc)})
            outcome.error = str(exc)
            await self._on_finished(job, outcome)
            return

        self._jobs_dir.mkdir(parents=True, exist_ok=True)
        csv_path = self._jobs_dir / f"books-{time.strftime('%Y%m%d-%H%M%S')}-{job.id}.csv"
        barren = 0

        try:
            for index, book in enumerate(job.books, start=1):
                if job.cancelled or self._shutdown.is_set():
                    outcome.cancelled = True
                    break

                progress.current = book.title
                await self._on_progress(job, progress)

                result = await loop.run_in_executor(
                    self._executor, session.lookup, book.title, book.author, index
                )

                progress.done = index
                if result.status is LookupStatus.FOUND and result.record is not None:
                    try:
                        await loop.run_in_executor(
                            self._executor, append_row, result.record, csv_path
                        )
                    except OSError as exc:
                        # Found but undeliverable: one failed book, not a lost batch.
                        log.error(
                            "could not write the result row",
                            extra={"job": job.id, "path": str(csv_path), "error": str(exc)},
                        )
                        progress.failed += 1
                        outcome.failures.append((book, f"could not be saved: {exc}"))
                        await self._on_progress(job, progress)
                        continue

                    progress.found += 1
                    outcome.csv_path = csv_path
                    if job.annotate or job.research:
                        barren = 0 if _enriched(result.record, job) else barren + 1
                        if barren == DEGRADED_AFTER:
                            outcome.degraded = True
                            log.warning(
                                "model post-processing produced nothing",
                                extra={"job": job.id, "books": barren},
                            )
                else:
                    if result.status is LookupStatus.NO_MATCH:
                        progress.no_match += 1
                    else:
                        progress.failed += 1
                    outcome.failures.append((book, result.reason or result.status.value))

                await self._on_progress(job, progress)
        except Exception as exc:
            # Reported, not raised: `run()` would swallow it and the user would get no
            # reply at all, while the books already in the CSV are worth delivering.
            log.exception("job aborted", extra={"job": job.id, "error": str(exc)})
            outcome.error = str(exc)
        finally:
            progress.current = ""
            await loop.run_in_executor(self._executor, session.close)
            prune_job_files(self._jobs_dir)

        log.info(
            "job finished",
            extra={
                "job": job.id,
                "found": progress.found,
                "no_match": progress.no_match,
                "failed": progress.failed,
                "cancelled": outcome.cancelled,
                "seconds": round(progress.elapsed),
            },
        )
        await self._on_finished(job, outcome)
