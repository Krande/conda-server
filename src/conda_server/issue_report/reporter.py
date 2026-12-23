"""Queue failures and post them to the issue tracker in the background.

A failing request or job calls :func:`report_exception`, which captures
the exception and puts it on a bounded in-memory queue — it never
awaits, never touches the database or the network, and never raises.
One background task (started by the app's lifespan) does the rest:

1. scrub the failure and reduce it to a fingerprint;
2. count it on the fingerprint's row in ``failure_fingerprints``;
3. post: a new fingerprint opens an issue labelled
   ``failure-fp:<hash>``; a repeat comments on it at most once an hour
   with the number of occurrences since the last comment, reopening the
   issue if it was closed.

New issues are capped per hour across the whole deployment (counted
from ``issue_report_posts``), so a crash loop can't flood the tracker.
A failed post is retried with exponential backoff; every attempt's
outcome is recorded for the admin panel. State lives in the database,
so several pods share dedup, the cap, and the backoff; a short lease on
the fingerprint row stops two pods posting the same one at once.

Until step 2 commits, a failure exists only in memory. A database error
there is retried a few times before the failure is dropped, and stopping
the worker stores what is still queued, for the next flush to post.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import traceback as tb_module
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.engine import make_url

from conda_server.config import get_settings
from conda_server.db import get_sessionmaker
from conda_server.issue_report.body import comment_body, issue_body, issue_title
from conda_server.issue_report.client import IssueClient, IssueClientError
from conda_server.issue_report.fingerprint import FailureShape, fingerprint, shape_of
from conda_server.issue_report.scrub import REDACTED, Scrubber, tidy_paths
from conda_server.issue_report.settings import (
    IssueReportConfig,
    config_problem,
    load_config,
    read_token,
)
from conda_server.logging import get_logger
from conda_server.models import Channel, FailureFingerprint, IssueReportPost, Package, User

log = get_logger(__name__)

LABEL_PREFIX = "failure-fp:"
EXTRA_LABELS = ("auto-reported",)
COMMENT_INTERVAL = timedelta(hours=1)
QUEUE_MAX = 500
CLAIM_TTL = timedelta(minutes=2)
BACKOFF_BASE = timedelta(minutes=1)
BACKOFF_MAX = timedelta(hours=1)
RATE_LIMIT_RETRY = timedelta(minutes=10)
FLUSH_INTERVAL = 60.0
NAMES_TTL = timedelta(minutes=5)
POSTS_TTL = timedelta(days=30)
#: Fingerprints flushed per tick: bounds how long one tick can take.
FLUSH_BATCH = 20
#: Seconds between attempts to read the settings when the worker starts.
STARTUP_RETRY = 10.0
#: Seconds to wait before each retry of storing a failure; then it's dropped.
STORE_RETRY_DELAYS = (1.0, 5.0, 30.0)
#: Seconds a stopping worker gives the step in progress to finish, and then
#: again to storing what is still queued.
SHUTDOWN_GRACE = 5.0

_REPORTED_ATTR = "_conda_server_failure_reported"


@dataclass(frozen=True)
class Failure:
    """A failure as captured at the moment it happened: raw, unscrubbed,
    held only in memory until the worker scrubs it."""

    kind: str
    where: str
    shape: FailureShape
    traceback: str
    occurred_at: datetime


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite hands timezone-aware columns back naive; they were stored as UTC.
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt


ClientFactory = Callable[[IssueReportConfig, str], IssueClient]


def _default_client(cfg: IssueReportConfig, token: str) -> IssueClient:
    return IssueClient(forge=cfg.forge, repo=cfg.repo or "", token=token, base_url=cfg.base_url)


@dataclass
class Reporter:
    client_factory: ClientFactory = _default_client
    #: Whether reporting is on, as last read from the database. Lets
    #: :meth:`submit` drop failures without queueing them when it's off.
    enabled: bool = False
    _queue: asyncio.Queue[Failure] | None = None
    _names: dict[str, list[str]] = field(default_factory=dict)
    _names_at: datetime | None = None
    _last_prune: datetime | None = None
    #: Taken off the queue by the worker, not yet stored or dropped.
    _unsaved: Failure | None = None
    dropped: int = 0

    # -- capture (request/job side) ----------------------------------------

    @property
    def queue(self) -> asyncio.Queue[Failure]:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=QUEUE_MAX)
        return self._queue

    def submit(self, failure: Failure) -> None:
        if not self.enabled:
            return
        try:
            self.queue.put_nowait(failure)
        except asyncio.QueueFull:
            self.dropped += 1

    def reset(self) -> None:
        """Forget queued failures and caches (tests)."""
        self._queue = None
        self._names = {}
        self._names_at = None
        self._last_prune = None
        self._unsaved = None
        self.enabled = False
        self.dropped = 0

    # -- worker ------------------------------------------------------------

    async def run(self) -> None:
        """Process the queue and flush pending repeats, until cancelled."""
        try:
            await self._work()
        except asyncio.CancelledError:
            await self._finish(asyncio.create_task(self._store_unsaved()))
            raise

    async def _work(self) -> None:
        while True:
            try:
                await self._step(self.refresh_enabled())
                break
            except Exception:
                log.exception("issue_report.worker_error")
            await asyncio.sleep(STARTUP_RETRY)

        last_flush = _now()
        while True:
            with contextlib.suppress(TimeoutError):
                self._unsaved = await asyncio.wait_for(self.queue.get(), timeout=FLUSH_INTERVAL)
            try:
                if self._unsaved is not None:
                    stored = await self._store_with_retry(self._unsaved)
                    if stored is not None:
                        await self._step(self._post(*stored))
                if (_now() - last_flush).total_seconds() >= FLUSH_INTERVAL:
                    last_flush = _now()
                    await self._step(self.refresh_enabled())
                    await self._step(self.flush())
            except Exception:
                # The reporter must never be the thing that crash-loops.
                log.exception("issue_report.worker_error")

    async def _step[T](self, coro: Coroutine[Any, Any, T]) -> T:
        """Await ``coro`` so that cancelling the worker doesn't cut it off.

        A cancellation in the middle of a database call discards the
        connection, and the cleanup that then fails replaces the
        CancelledError; between creating an issue and recording it, it gets
        the same failure posted again. So the step runs in its own task and
        has ``SHUTDOWN_GRACE`` to finish. Either way the cancellation goes on
        from here, whatever the step makes of it.
        """
        task = asyncio.create_task(coro)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await self._finish(task)
            raise

    async def _finish(self, task: asyncio.Task[Any]) -> None:
        """Give ``task`` a bounded time to end; never raises its error."""
        await asyncio.wait({task}, timeout=SHUTDOWN_GRACE)
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=1)
        if task.done() and not task.cancelled() and (exc := task.exception()):
            log.warning("issue_report.step_failed_at_shutdown", error=type(exc).__name__)

    async def _store_with_retry(self, failure: Failure) -> tuple[int, IssueReportConfig] | None:
        for delay in (*STORE_RETRY_DELAYS, None):
            try:
                return await self._step(self._store(failure))
            except Exception:
                if self._unsaved is None:
                    # Failed after the commit: stored, and the flush posts it.
                    log.exception("issue_report.worker_error")
                    return None
                if delay is None:
                    self._unsaved = None
                    self.dropped += 1
                    log.exception("issue_report.dropped", kind=failure.kind)
                    return None
                log.warning("issue_report.store_retry", delay=delay, exc_info=True)
            await asyncio.sleep(delay)
        return None

    async def _store_unsaved(self) -> None:
        """Store, without posting, what a stopping worker still holds."""
        pending = [self._unsaved] if self._unsaved is not None else []
        while not self.queue.empty():
            pending.append(self.queue.get_nowait())
        self._unsaved = None
        lost = len(pending)
        try:
            for failure in pending:
                try:
                    await self._store(failure)
                    lost -= 1
                except Exception:
                    log.exception("issue_report.worker_error")
        finally:
            if lost:
                self.dropped += lost
                log.warning("issue_report.lost_at_shutdown", count=lost)

    async def drain(self) -> None:
        """Process everything queued, then flush (tests)."""
        while self._queue is not None and not self._queue.empty():
            await self.process(self._queue.get_nowait())
        await self.flush()

    async def refresh_enabled(self) -> IssueReportConfig:
        async with get_sessionmaker()() as session:
            cfg = await load_config(session)
        self.enabled = cfg.enabled
        return cfg

    async def process(self, failure: Failure) -> None:
        """Store one failure, then try to post it."""
        stored = await self._store(failure)
        if stored is not None:
            await self._post(*stored)

    async def _store(self, failure: Failure) -> tuple[int, IssueReportConfig] | None:
        """Scrub, fingerprint and count one failure. Returns the row to post,
        or ``None`` when reporting is off."""
        async with get_sessionmaker()() as session:
            cfg = await load_config(session)
        self.enabled = cfg.enabled
        if not cfg.enabled:
            self._forget(failure)
            return None

        scrubber = await self._scrubber()
        message = scrubber.scrub(failure.shape.message)
        trace = scrubber.scrub(tidy_paths(failure.traceback))
        fp = fingerprint(
            FailureShape(
                error_type=failure.shape.error_type,
                message=message,
                frames=failure.shape.frames,
            ),
            where=failure.where,
        )
        if scrubber.refs:
            # The admin's way back from a hash in the tracker to the value.
            log.info(
                "issue_report.refs",
                fingerprint=fp,
                refs={f"{kind}:{h}": value for (kind, h), value in scrubber.refs.items()},
            )

        sm = get_sessionmaker()
        async with sm() as session:
            row = (
                await session.execute(
                    select(FailureFingerprint).where(FailureFingerprint.fingerprint == fp)
                )
            ).scalar_one_or_none()
            if row is None:
                row = FailureFingerprint(
                    fingerprint=fp,
                    kind=failure.kind[:64],
                    where=failure.where[:255],
                    error_type=failure.shape.error_type[:255],
                    first_seen=failure.occurred_at,
                    last_seen=failure.occurred_at,
                    total_count=0,
                    unreported_count=0,
                    failed_attempts=0,
                )
                session.add(row)
            row.total_count = (row.total_count or 0) + 1
            row.unreported_count = (row.unreported_count or 0) + 1
            row.last_seen = failure.occurred_at
            row.last_message = message
            row.last_traceback = trace
            await session.commit()
            # Before the session closes: an error there mustn't count it twice.
            self._forget(failure)
            row_id = row.id

        log.info("issue_report.failure", fingerprint=fp, kind=failure.kind, where=failure.where)
        return row_id, cfg

    def _forget(self, failure: Failure) -> None:
        if self._unsaved is failure:
            self._unsaved = None

    async def flush(self) -> None:
        """Post what's due: repeats whose hour has passed, new fingerprints
        the rate limit held back, posts waiting out a backoff."""
        now = _now()
        async with get_sessionmaker()() as session:
            cfg = await load_config(session)
            self.enabled = cfg.enabled
            if self._last_prune is None or now - self._last_prune > timedelta(hours=1):
                self._last_prune = now
                await session.execute(
                    delete(IssueReportPost).where(IssueReportPost.created_at < now - POSTS_TTL)
                )
                await session.commit()
            if not cfg.enabled:
                return
            ids = list(
                (
                    await session.execute(
                        select(FailureFingerprint.id)
                        .where(
                            FailureFingerprint.unreported_count > 0,
                            or_(
                                FailureFingerprint.next_attempt_at.is_(None),
                                FailureFingerprint.next_attempt_at <= now,
                            ),
                            or_(
                                FailureFingerprint.issue_number.is_(None),
                                FailureFingerprint.last_posted_at.is_(None),
                                FailureFingerprint.last_posted_at <= now - COMMENT_INTERVAL,
                                FailureFingerprint.issue_target != cfg.target,
                            ),
                        )
                        .order_by(FailureFingerprint.last_seen.desc())
                        .limit(FLUSH_BATCH)
                    )
                ).scalars()
            )
        for row_id in ids:
            await self._post(row_id, cfg)

    # -- posting -----------------------------------------------------------

    async def _claim(self, row_id: int) -> bool:
        now = _now()
        async with get_sessionmaker()() as session:
            result = await session.execute(
                update(FailureFingerprint)
                .where(
                    FailureFingerprint.id == row_id,
                    or_(
                        FailureFingerprint.claimed_until.is_(None),
                        FailureFingerprint.claimed_until < now,
                    ),
                    or_(
                        FailureFingerprint.next_attempt_at.is_(None),
                        FailureFingerprint.next_attempt_at <= now,
                    ),
                )
                .values(claimed_until=now + CLAIM_TTL)
            )
            await session.commit()
            return (getattr(result, "rowcount", 0) or 0) == 1

    async def _post(self, row_id: int, cfg: IssueReportConfig) -> None:
        token = read_token()
        if token is None or config_problem(cfg) is not None:
            # Visible in the panel's status; nothing to record per failure.
            return
        if not await self._claim(row_id):
            return

        sm = get_sessionmaker()
        action = "open"
        try:
            async with sm() as session:
                row = await session.get(FailureFingerprint, row_id)
                if row is None or (row.unreported_count or 0) <= 0:
                    return
                if row.issue_target != cfg.target:
                    # The admin pointed reporting at another tracker.
                    row.issue_number = None
                    row.issue_url = None
                    row.issue_target = cfg.target
                    row.last_posted_at = None

                client = self.client_factory(cfg, token)
                label = LABEL_PREFIX + row.fingerprint
                now = _now()

                if row.issue_number is None:
                    found = await client.find_by_label(label)
                    if found is not None:
                        row.issue_number = found.number
                        row.issue_url = found.html_url
                        row.last_posted_at = None

                if row.issue_number is None:
                    if await self._new_issues_last_hour(session) >= cfg.max_new_issues_per_hour:
                        row.next_attempt_at = now + RATE_LIMIT_RETRY
                        await self._record(session, row, "open", "rate_limited", None)
                        await session.commit()
                        log.warning("issue_report.rate_limited", fingerprint=row.fingerprint)
                        return
                    issue = await client.create_issue(
                        title=issue_title(
                            error_type=row.error_type,
                            message=row.last_message or "",
                            where=row.where,
                        ),
                        body=issue_body(
                            fingerprint=row.fingerprint,
                            kind=row.kind,
                            where=row.where,
                            error_type=row.error_type,
                            message=row.last_message or "",
                            traceback=row.last_traceback or "",
                            first_seen=_aware(row.first_seen),
                            last_seen=_aware(row.last_seen),
                            count=row.total_count,
                        ),
                        labels=[label, *EXTRA_LABELS],
                    )
                    row.issue_number = issue.number
                    row.issue_url = issue.html_url
                else:
                    last = _aware(row.last_posted_at)
                    if last is not None and now - last < COMMENT_INTERVAL:
                        return  # the flush picks it up once the hour is over
                    try:
                        current = await client.get_issue(row.issue_number)
                    except IssueClientError as exc:
                        if exc.status in (404, 410):
                            # Deleted on the tracker: open a fresh one next time.
                            row.issue_number = None
                            row.issue_url = None
                            await session.commit()
                            return
                        raise
                    reopened = False
                    if current.state == "closed":
                        action = "reopen"
                        await client.reopen(row.issue_number)
                        reopened = True
                    else:
                        action = "comment"
                    await client.comment(
                        row.issue_number,
                        body=comment_body(
                            new_count=row.unreported_count,
                            total=row.total_count,
                            last_seen=_aware(row.last_seen),
                            message=row.last_message or "",
                            reopened=reopened,
                        ),
                    )
                row.unreported_count = 0
                row.last_posted_at = now
                row.failed_attempts = 0
                row.next_attempt_at = None
                await self._record(session, row, action, "ok", None)
                await session.commit()
                log.info(
                    "issue_report.posted",
                    fingerprint=row.fingerprint,
                    action=action,
                    issue=row.issue_number,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await self._failed(row_id, action, exc, token)
        finally:
            async with sm() as session:
                await session.execute(
                    update(FailureFingerprint)
                    .where(FailureFingerprint.id == row_id)
                    .values(claimed_until=None)
                )
                await session.commit()

    async def _failed(self, row_id: int, action: str, exc: Exception, token: str) -> None:
        error = str(exc) if isinstance(exc, IssueClientError) else f"{type(exc).__name__}: {exc}"
        error = error.replace(token, REDACTED)[:2000]
        async with get_sessionmaker()() as session:
            row = await session.get(FailureFingerprint, row_id)
            if row is None:
                return
            row.failed_attempts = (row.failed_attempts or 0) + 1
            delay = min(BACKOFF_BASE * (2 ** (row.failed_attempts - 1)), BACKOFF_MAX)
            row.next_attempt_at = _now() + delay
            await self._record(session, row, action, "error", error)
            await session.commit()
        log.warning("issue_report.post_failed", action=action, error=error)

    async def _new_issues_last_hour(self, session: Any) -> int:
        result = await session.execute(
            select(func.count())
            .select_from(IssueReportPost)
            .where(
                IssueReportPost.action == "open",
                IssueReportPost.outcome == "ok",
                IssueReportPost.created_at >= _now() - timedelta(hours=1),
            )
        )
        return int(result.scalar_one())

    async def _record(
        self, session: Any, row: FailureFingerprint, action: str, outcome: str, error: str | None
    ) -> None:
        session.add(
            IssueReportPost(
                fingerprint=row.fingerprint,
                action=action,
                outcome=outcome,
                issue_number=row.issue_number,
                issue_url=row.issue_url,
                error=error,
                created_at=_now(),
            )
        )

    # -- scrubbing inputs --------------------------------------------------

    async def _scrubber(self) -> Scrubber:
        now = _now()
        if self._names_at is None or now - self._names_at > NAMES_TTL:
            self._names = await _load_sensitive_names()
            self._names_at = now
        settings = get_settings()
        secret = settings.auth.session_secret
        return Scrubber(
            key=hashlib.sha256(b"issue-report-refs\x00" + secret.encode()).digest(),
            secrets=_configured_secrets(),
            names=self._names,
        )


async def _load_sensitive_names() -> dict[str, list[str]]:
    """Every value the scrubber must hash that no pattern recognises:
    who the users are, and what the private channels are called and hold."""
    async with get_sessionmaker()() as session:
        users = (await session.execute(select(User.email, User.username, User.subject))).all()
        private_channels = list(
            (await session.execute(select(Channel.name).where(Channel.private.is_(True)))).scalars()
        )
        private_packages = list(
            (
                await session.execute(
                    select(Package.name)
                    .join(Channel, Package.channel_id == Channel.id)
                    .where(Channel.private.is_(True))
                    .distinct()
                )
            ).scalars()
        )
    user_values = [v for row in users for v in row if v]
    return {"user": user_values, "channel": private_channels, "package": private_packages}


def _configured_secrets() -> list[str]:
    s = get_settings()
    values = [
        read_token() or "",
        s.auth.session_secret,
        s.auth.oidc.client_secret or "",
        s.storage.secret_access_key or "",
        s.storage.access_key_id or "",
    ]
    try:
        password = make_url(s.database.url).password
    except Exception:
        password = None
    if password:
        values.append(str(password))
    return [v for v in values if v]


reporter = Reporter()


def report_exception(exc: BaseException, *, kind: str, where: str) -> None:
    """Hand a failure to the reporter. Safe to call from any except block:
    never raises, never blocks, and reports a given exception only once
    (a job that reports and re-raises isn't reported again by the
    request middleware)."""
    try:
        if getattr(exc, _REPORTED_ATTR, False):
            return
        with contextlib.suppress(Exception):
            setattr(exc, _REPORTED_ATTR, True)
        if not reporter.enabled:
            return
        failure = Failure(
            kind=kind,
            where=where,
            shape=shape_of(exc),
            traceback="".join(tb_module.format_exception(exc)),
            occurred_at=_now(),
        )
        reporter.submit(failure)
    except Exception:
        log.exception("issue_report.capture_failed")
