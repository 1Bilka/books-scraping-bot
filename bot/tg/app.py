"""The bot: what it says, and how it is started."""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import InvalidToken, NetworkError, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)

from ..lookup import LookupOptions
from ..models import Annotator, ModelError, Researcher
from .config import TOKEN_ENV, TelegramConfig, TelegramConfigError
from .config import from_env as config_from_env
from .jobs import Job, JobOutcome, Progress, Worker, prune_job_files
from .parse import BookRequest, parse_books

log = logging.getLogger(__name__)

# Telegram's own caps.
MESSAGE_LIMIT = 4096
CAPTION_LIMIT = 1024

BAR_WIDTH = 10
TITLE_WIDTH = 60

# Observed seconds per book, per stage, so a scrape-only batch is not quoted the
# time of a fully enriched one.
SCRAPE_SECONDS = (10, 20)
ANNOTATION_SECONDS = (5, 15)
RESEARCH_SECONDS = (20, 90)

HELP = (
    "Send me a list of books, one per line:\n"
    "\n"
    "  Дюна | Френк Герберт\n"
    "  1984 | Джордж Орвелл\n"
    "\n"
    "The author is optional but improves matching. Lines starting with # are "
    "ignored. For a single book you can also use /lookup Дюна | Френк Герберт\n"
    "\n"
    "I will confirm what I parsed, you pick whether to run the model steps, and "
    "I send back a CSV.\n"
    "\n"
    "/status - what I am working on\n"
    "/cancel - stop your batch\n"
)


@dataclass
class Pending:
    """A parsed batch waiting for the user to press Run."""

    id: str
    chat_id: int
    user_id: int
    books: list[BookRequest]
    annotate: bool
    research: bool


@dataclass
class _View:
    message_id: int
    text: str
    at: float


def _ellipsis(text: str, width: int) -> str:
    return text if len(text) <= width else text[: width - 1] + "…"


def _bar(done: int, total: int) -> str:
    filled = round(BAR_WIDTH * done / total) if total else 0
    return "▓" * filled + "░" * (BAR_WIDTH - filled)


def _minutes(seconds: float) -> str:
    if seconds < 90:
        return f"{round(seconds)}s"
    return f"{round(seconds / 60)} min"


def _span(low: float, high: float) -> str:
    """'6-12 min' rather than '6 min-12 min'."""
    lo, hi = _minutes(low), _minutes(high)
    unit = hi.lstrip("0123456789")
    return f"{lo.removesuffix(unit)}-{hi}" if lo.endswith(unit) else f"{lo}-{hi}"


def _chunks(lines: list[str], limit: int = MESSAGE_LIMIT) -> list[str]:
    """Group lines into messages that fit."""
    out: list[str] = []
    buffer: list[str] = []
    size = 0
    for line in lines:
        line = _ellipsis(line, limit - 1)
        if buffer and size + len(line) + 1 > limit:
            out.append("\n".join(buffer))
            buffer, size = [], 0
        buffer.append(line)
        size += len(line) + 1
    if buffer:
        out.append("\n".join(buffer))
    return out


def render_progress(progress: Progress) -> str:
    """A fixed-size status line - never a growing list, which would hit the cap."""
    lines = [f"{progress.done}/{progress.total}  {_bar(progress.done, progress.total)}"]

    tally = [f"{progress.found} found"]
    if progress.no_match:
        tally.append(f"{progress.no_match} no match")
    if progress.failed:
        tally.append(f"{progress.failed} failed")
    lines.append(" · ".join(tally))

    if progress.current:
        lines.append(_ellipsis(progress.current, TITLE_WIDTH))
    eta = progress.eta
    if eta is not None:
        lines.append(f"about {_minutes(eta)} left")
    return "\n".join(lines)


def render_confirmation(pending: Pending, rejected: list[str]) -> str:
    steps = [name for name, on in (("annotation", pending.annotate), ("research", pending.research)) if on]

    books = len(pending.books)
    calls = books * ((1 if pending.annotate else 0) + (1 if pending.research else 0))
    stages = [SCRAPE_SECONDS]
    if pending.annotate:
        stages.append(ANNOTATION_SECONDS)
    if pending.research:
        stages.append(RESEARCH_SECONDS)
    low = books * sum(stage[0] for stage in stages)
    high = books * sum(stage[1] for stage in stages)

    lines = [
        f"{len(pending.books)} book(s) ready.",
        f"Post-processing: {' + '.join(steps) if steps else 'none'}",
        f"{calls} model call(s) · roughly {_span(low, high)}",
    ]
    if rejected:
        lines.append("")
        lines.append(f"{len(rejected)} line(s) skipped:")
        lines.extend(f"  {line}" for line in rejected[:5])
        if len(rejected) > 5:
            lines.append(f"  … and {len(rejected) - 5} more")
    return "\n".join(lines)


def render_keyboard(pending: Pending) -> InlineKeyboardMarkup:
    def toggle(label: str, on: bool, action: str) -> InlineKeyboardButton:
        return InlineKeyboardButton(
            f"{label} {'✅' if on else '✖'}", callback_data=f"{action}:{pending.id}"
        )

    return InlineKeyboardMarkup(
        [
            [toggle("Annotation", pending.annotate, "a"), toggle("Research", pending.research, "r")],
            [
                InlineKeyboardButton("Run", callback_data=f"go:{pending.id}"),
                InlineKeyboardButton("Cancel", callback_data=f"x:{pending.id}"),
            ],
        ]
    )


class BotApp:
    """Wires the handlers to the worker."""

    # Telegram tolerates roughly one edit a second per chat; a book takes far
    # longer than that, so this only guards against bursts.
    EDIT_INTERVAL = 3.0

    def __init__(self, config: TelegramConfig, options: LookupOptions, data_dir: Path) -> None:
        self.config = config
        self.jobs_dir = data_dir / "results" / "jobs"
        self.pending: dict[str, Pending] = {}
        self._views: dict[str, _View] = {}

        self.application = (
            Application.builder().token(config.token).post_init(self._post_init).build()
        )
        self.worker = Worker(
            options=options,
            jobs_dir=self.jobs_dir,
            on_progress=self._on_progress,
            on_finished=self._on_finished,
        )
        self._stopping = False
        self._register()

    def run(self) -> None:
        # PTB's own signal handling drives the loop straight to shutdown, which
        # blocks on the worker thread. Ours lets the worker finish its book and
        # stop the application itself.
        self.application.run_polling(stop_signals=None)

    # --- lifecycle ---------------------------------------------------------

    async def _post_init(self, application: Application) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, self._request_shutdown, sig)
        self._worker_task = asyncio.create_task(self.worker.run(), name="job-worker")
        # Logged here rather than at startup: by now the token has been accepted,
        # so this line means the bot is genuinely reachable.
        log.info(
            "telegram bot ready",
            extra={
                "username": application.bot.username,
                "allowed_users": self.config.audience,
                "max_batch": self.config.max_batch,
            },
        )

    def _request_shutdown(self, sig: signal.Signals) -> None:
        if self._stopping:
            return
        self._stopping = True
        log.warning("shutdown requested", extra={"signal": sig.name})
        asyncio.get_running_loop().create_task(self._shutdown(), name="shutdown")

    async def _shutdown(self) -> None:
        self.worker.stop()
        await self._worker_task

        # `stop_running()` does nothing until the application reports itself
        # running, and it only starts *after* post_init, where the signal handlers
        # above are installed. A signal arriving in that window would otherwise be
        # swallowed - and since the worker has stopped by then, nothing would ever
        # ask again and the process would ignore SIGTERM for good.
        while not self.application.running:
            await asyncio.sleep(0.05)
        self.application.stop_running()

    # --- handlers ----------------------------------------------------------

    def _register(self) -> None:
        app = self.application
        # group -1 so the allowlist runs before anything that could cost money.
        app.add_handler(TypeHandler(Update, self._guard), group=-1)
        app.add_handler(CommandHandler(("start", "help"), self._help))
        app.add_handler(CommandHandler("status", self._status))
        app.add_handler(CommandHandler("cancel", self._cancel))
        app.add_handler(CommandHandler("lookup", self._submit))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._submit))
        app.add_handler(CallbackQueryHandler(self._callback))
        app.add_error_handler(self._on_error)

    async def _on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Keep PTB's own failures to one line, not a multi-page traceback."""
        error = context.error
        if isinstance(error, NetworkError):
            log.warning("telegram network error", extra={"error": str(error)})
            return
        log.error("telegram update failed", exc_info=error)

    async def _guard(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        user = update.effective_user
        if user is not None and self.config.allows(user.id):
            return
        log.warning(
            "unauthorised request",
            extra={
                "user_id": user.id if user else None,
                "username": user.username if user else None,
            },
        )
        refusal = "Not authorised. Ask the owner to add your Telegram id."
        if update.callback_query is not None:
            await update.callback_query.answer(refusal, show_alert=True)
        elif update.effective_message is not None:
            await update.effective_message.reply_text(refusal)
        raise ApplicationHandlerStop

    async def _help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        await update.effective_message.reply_text(HELP)

    async def _status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        depth = self.worker.depth()
        mine = self.worker.job_for(update.effective_user.id)
        lines = [f"{depth} batch(es) in the queue." if depth else "Idle."]
        if mine is not None:
            state = "running" if mine is self.worker.current else "queued"
            lines.append(f"Yours: {len(mine.books)} book(s), {state}.")
        await update.effective_message.reply_text("\n".join(lines))

    async def _cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        job = self.worker.cancel(update.effective_user.id)
        if job is None:
            await update.effective_message.reply_text("You have nothing queued.")
        elif job is self.worker.current:
            await update.effective_message.reply_text(
                "Cancelling - I will stop after the book I am on and send what I have."
            )
        else:
            await update.effective_message.reply_text("Cancelled before it started.")

    async def _submit(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        message = update.effective_message
        user_id = update.effective_user.id

        if self.worker.job_for(user_id) is not None:
            await message.reply_text(
                "You already have a batch in progress. /status to see it, /cancel to stop it."
            )
            return

        books, rejected = parse_books(message.text or "")
        if not books:
            if rejected:
                skipped = "\n".join(f"  {line}" for line in rejected[:10])
                await message.reply_text(f"I could not use any of those lines:\n{skipped}")
            else:
                await message.reply_text(f"I could not find a book in that.\n\n{HELP}")
            return

        if len(books) > self.config.max_batch:
            await message.reply_text(
                f"{len(books)} books is over the limit of {self.config.max_batch}. "
                "Send them in smaller batches."
            )
            return

        # A batch the user never confirmed is superseded, not kept around; its
        # buttons then answer "expired" instead of accumulating.
        for stale in [key for key, item in self.pending.items() if item.user_id == user_id]:
            del self.pending[stale]

        pending = Pending(
            id=uuid4().hex[:8],
            chat_id=message.chat_id,
            user_id=user_id,
            books=books,
            annotate=self.config.default_annotate,
            research=self.config.default_research,
        )
        self.pending[pending.id] = pending
        await message.reply_text(
            render_confirmation(pending, rejected), reply_markup=render_keyboard(pending)
        )

    async def _callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        # Answer first: Telegram spins the button for ten seconds otherwise.
        await query.answer()

        action, _, pending_id = (query.data or "").partition(":")
        pending = self.pending.get(pending_id)
        if pending is None or pending.user_id != update.effective_user.id:
            await query.edit_message_text("That request expired. Send the list again.")
            return

        if action in ("a", "r"):
            if action == "a":
                pending.annotate = not pending.annotate
            else:
                pending.research = not pending.research
            await query.edit_message_text(
                render_confirmation(pending, []), reply_markup=render_keyboard(pending)
            )
            return

        del self.pending[pending_id]

        if action == "x":
            await query.edit_message_text("Cancelled.")
            return

        job = Job(
            id=pending.id,
            chat_id=pending.chat_id,
            user_id=pending.user_id,
            books=pending.books,
            annotate=pending.annotate,
            research=pending.research,
        )
        ahead = self.worker.submit(job)
        await query.edit_message_text(
            f"Queued: {len(job.books)} book(s)."
            + (f" {ahead} batch(es) ahead of you." if ahead else " Starting now.")
        )

    # --- worker callbacks --------------------------------------------------

    async def _on_progress(self, job: Job, progress: Progress) -> None:
        text = render_progress(progress)
        view = self._views.get(job.id)
        now = time.monotonic()

        try:
            if view is None:
                message = await self.application.bot.send_message(chat_id=job.chat_id, text=text)
                self._views[job.id] = _View(message.message_id, text, now)
                return
            # An unchanged edit is an error from Telegram's point of view, and
            # most ticks are unchanged.
            if text == view.text or now - view.at < self.EDIT_INTERVAL:
                return
            view.text, view.at = text, now
            await self.application.bot.edit_message_text(
                chat_id=job.chat_id, message_id=view.message_id, text=text
            )
        except TelegramError as exc:
            # Progress is decoration; never let it take a job down.
            log.debug("progress update skipped", extra={"job": job.id, "error": str(exc)})

    async def _say(self, chat_id: int, text: str) -> None:
        """Send one message, reporting failure instead of raising.

        Every terminal reply goes through here, so one refused message cannot lose
        a batch that scraped fine.
        """
        try:
            await self.application.bot.send_message(chat_id=chat_id, text=text)
        except TelegramError as exc:
            log.warning("could not send message", extra={"chat": chat_id, "error": str(exc)})

    async def _on_finished(self, job: Job, outcome: JobOutcome) -> None:
        self._views.pop(job.id, None)
        progress = outcome.progress

        if outcome.error and outcome.csv_path is None and not progress.done:
            await self._say(job.chat_id, f"Could not start: {outcome.error}")
            return

        headline = (
            f"{'Cancelled' if outcome.cancelled else 'Done'}: {progress.found} found"
            f", {progress.no_match} no match"
            + (f", {progress.failed} failed" if progress.failed else "")
            + f" of {progress.done}/{progress.total} in {_minutes(progress.elapsed)}."
        )
        if outcome.error:
            headline += f"\nStopped early: {outcome.error}"

        if outcome.csv_path is None:
            await self._say(job.chat_id, headline + "\nNothing to send.")
        else:
            try:
                with outcome.csv_path.open("rb") as handle:
                    await self.application.bot.send_document(
                        chat_id=job.chat_id,
                        document=handle,
                        filename=outcome.csv_path.name,
                        caption=_ellipsis(headline, CAPTION_LIMIT),
                    )
            except (TelegramError, OSError) as exc:
                log.warning(
                    "could not send the csv",
                    extra={"job": job.id, "path": str(outcome.csv_path), "error": str(exc)},
                )
                await self._say(
                    job.chat_id,
                    f"{headline}\nI could not upload the CSV ({exc}). "
                    f"It is on the server at {outcome.csv_path}.",
                )

        if outcome.degraded:
            await self._say(
                job.chat_id,
                "Heads up: the model returned nothing for several books in a row. "
                "These results may be scrape-only - check the OpenRouter key and credit.",
            )

        if outcome.failures:
            lines = ["Not in the CSV:"]
            lines += [f"  {book} - {reason}" for book, reason in outcome.failures]
            for chunk in _chunks(lines):
                await self._say(job.chat_id, chunk)


def _probe_models() -> dict[str, str]:
    """Report which post-processing steps are usable, without failing the start.

    A job asking for a step this could not build fails on its own with the same
    message, so refusing to start would only make a partly usable bot unavailable.
    """
    resolved = {}
    for name, build in (
        ("annotation_model", Annotator.from_env),
        ("research_model", Researcher.from_env),
    ):
        try:
            step = build()
        except ModelError as exc:
            log.warning("post-processing unavailable", extra={"step": name, "error": str(exc)})
            continue
        resolved[name] = step.model
    return resolved


def run(data_dir: Path, proxy: str | None = None) -> None:
    """Start the bot and block until it is signalled to stop.

    Raises `TelegramConfigError` if it could not start at all.
    """
    config = config_from_env()

    jobs_dir = data_dir / "results" / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    prune_job_files(jobs_dir)

    log.info("starting telegram bot", extra={"data_dir": str(data_dir), **_probe_models()})

    try:
        BotApp(config, LookupOptions(data_dir=data_dir, proxy=proxy), data_dir).run()
    except InvalidToken:
        # Deliberately not `str(exc)`: it quotes the token back into the log.
        raise TelegramConfigError(f"telegram rejected {TOKEN_ENV}") from None

    log.info("telegram bot stopped")
