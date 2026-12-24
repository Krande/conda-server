"""Failure reporting to a GitHub / Forgejo issue tracker, with the forge mocked."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from conda_server.db import get_sessionmaker
from conda_server.issue_report import reporter as reporter_module
from conda_server.issue_report.client import IssueClient
from conda_server.issue_report.fingerprint import fingerprint, normalize, shape_of
from conda_server.issue_report.reporter import report_exception, reporter
from conda_server.issue_report.scrub import Scrubber
from conda_server.issue_report.settings import IssueReportConfig, save_config
from conda_server.models import Channel, FailureFingerprint, IssueReportPost, Package, User
from tests.conftest import make_session_cookie

TOKEN = "ghp_TESTtoken0123456789abcdefABCDEF0123"
FORGEJO_URL = "https://git.example.org"


# --- a fake forge ---------------------------------------------------------


class FakeForge:
    """Just enough of the GitHub / Forgejo issues API, in memory."""

    def __init__(self, forge: str = "github") -> None:
        self.forge = forge
        self.issues: dict[int, dict[str, Any]] = {}
        self.labels: dict[str, int] = {}
        self.requests: list[httpx.Request] = []
        self.fail_with: int | None = None
        self.repo: dict[str, Any] = {
            "private": True,
            "has_issues": True,
            "permissions": {"pull": True, "triage": True, "push": False},
        }
        self.allow_write = True

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_with is not None:
            return httpx.Response(self.fail_with, json={"message": "boom"})
        prefix = "/repos/owner/tracker" if self.forge == "github" else "/api/v1/repos/owner/tracker"
        path = request.url.path
        assert path.startswith(prefix), path
        rest = path[len(prefix) :].strip("/")
        body = json.loads(request.content) if request.content else {}
        m = request.method

        if rest == "" and m == "GET":
            return httpx.Response(200, json=self.repo)
        if rest == "labels":
            if m == "GET":
                page = int(request.url.params.get("page", "1"))
                items = [{"id": i, "name": n} for n, i in self.labels.items()]
                return httpx.Response(200, json=items if page == 1 else [])
            new_id = len(self.labels) + 100
            self.labels[body["name"]] = new_id
            return httpx.Response(201, json={"id": new_id, "name": body["name"]})
        if rest == "issues" and m == "GET":
            label = request.url.params.get("labels")
            found = [self._json(i) for i in self.issues.values() if label in i["labels"]]
            return httpx.Response(200, json=found)
        if rest == "issues" and m == "POST":
            if not self.allow_write:
                return httpx.Response(403, json={"message": "forbidden"})
            if not body.get("title"):
                return httpx.Response(422, json={"message": "title is required"})
            labels = body.get("labels", [])
            if self.forge == "forgejo":
                by_id = {i: n for n, i in self.labels.items()}
                if not all(isinstance(x, int) and x in by_id for x in labels):
                    return httpx.Response(422, json={"message": "labels must be ids"})
                labels = [by_id[x] for x in labels]
            number = len(self.issues) + 1
            self.issues[number] = {
                "number": number,
                "title": body["title"],
                "body": body["body"],
                "labels": labels,
                "state": "open",
                "comments": [],
            }
            return httpx.Response(201, json=self._json(self.issues[number]))
        m_issue = re.fullmatch(r"issues/(\d+)(/comments)?", rest)
        if m_issue:
            issue = self.issues.get(int(m_issue.group(1)))
            if issue is None:
                return httpx.Response(404, json={"message": "not found"})
            if m_issue.group(2):
                issue["comments"].append(body["body"])
                return httpx.Response(201, json={"id": 1})
            if m == "PATCH":
                issue["state"] = body.get("state", issue["state"])
            return httpx.Response(200, json=self._json(issue))
        return httpx.Response(404, json={"message": f"unhandled {m} {rest}"})

    def _json(self, issue: dict[str, Any]) -> dict[str, Any]:
        return {
            "number": issue["number"],
            "state": issue["state"],
            "html_url": f"https://forge.test/owner/tracker/issues/{issue['number']}",
            "labels": [{"name": n} for n in issue["labels"]],
            "title": issue["title"],
        }

    def everything_posted(self) -> str:
        """Every byte that reached the forge."""
        return "\n".join(r.content.decode() for r in self.requests if r.content)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(reporter_module, "_now", c)
    return c


@pytest.fixture
def forge(monkeypatch) -> FakeForge:
    fake = FakeForge("github")
    monkeypatch.setenv("ISSUE_REPORT_TOKEN", TOKEN)
    monkeypatch.setattr(
        reporter,
        "client_factory",
        lambda cfg, token: IssueClient(
            forge=cfg.forge,
            repo=cfg.repo or "",
            token=token,
            base_url=cfg.base_url,
            transport=httpx.MockTransport(fake.handler),
        ),
    )
    reporter.reset()
    yield fake
    reporter.reset()


async def _configure(**overrides: Any) -> None:
    cfg = IssueReportConfig(
        **{"enabled": True, "forge": "github", "repo": "owner/tracker", **overrides}
    )
    async with get_sessionmaker()() as session:
        await save_config(session, cfg)
        await session.commit()
    reporter.enabled = cfg.enabled


def _raise_in_reindex(message: str) -> None:
    def inner() -> None:
        raise RuntimeError(message)

    try:
        inner()
    except RuntimeError as exc:
        report_exception(exc, kind="reindex", where="reindex")


async def _posts() -> list[IssueReportPost]:
    async with get_sessionmaker()() as session:
        return list(
            (await session.execute(select(IssueReportPost).order_by(IssueReportPost.id))).scalars()
        )


# --- fingerprint ----------------------------------------------------------


def _exc(message: str) -> BaseException:
    def failing_step() -> None:
        raise KeyError(message)

    try:
        failing_step()
    except KeyError as exc:
        return exc
    raise AssertionError


def test_fingerprint_same_cause_same_hash():
    a = _exc(
        "object /data/chan-a/linux-64/pkg-1.2.3-0.conda missing at 2026-11-02T10:00:01Z "
        "(request 3f1c2b9e-0d4a-4c1e-9a77-2b6c1f0e9a11, id 42, etag deadbeefcafe1234)"
    )
    b = _exc(
        "object /srv/other/osx-arm64/thing-9.0-py312_1.conda missing at 2026-12-18T23:59:59.5+01:00 "
        "(request 00000000-1111-2222-3333-444444444444, id 7, etag 0123456789abcdef)"
    )
    assert fingerprint(shape_of(a), where="reindex") == fingerprint(shape_of(b), where="reindex")


def test_fingerprint_differs_by_cause_and_place():
    a = _exc("object missing")
    b = _exc("permission denied")
    assert fingerprint(shape_of(a)) != fingerprint(shape_of(b))
    assert fingerprint(shape_of(a), where="reindex") != fingerprint(
        shape_of(a), where="package upload"
    )


def test_fingerprint_ignores_line_numbers():
    # Frames are module:function, so the same failure raised from another
    # line (a different release) keys the same.
    shape = shape_of(_exc("x"))
    assert all(re.fullmatch(r"[\w.]+:[\w<>]+", f) for f in shape.frames)


def test_normalize_strips_noise():
    out = normalize("at 2026-01-02 03:04:05 in /a/b/c.py: 12 items, 0xdeadbeef, 'chan'")
    assert "2026" not in out and "/a/b" not in out and "12" not in out and "chan" not in out


# --- scrubbing ------------------------------------------------------------


def test_scrubber_unit():
    s = Scrubber(
        key=b"k",
        secrets=["hunter2secret"],
        names={"channel": ["acme-internal"], "user": ["jdoe"]},
    )
    text = (
        "Authorization: Bearer abcdef123456\n"
        "GET https://u:pw@host.example/x?X-Amz-Signature=abc\n"
        "password=hunter2secret, owner jane.doe@example.com in acme-internal by jdoe\n"
        "cs_abcdefghijklmnop failed for my-secret-pkg-1.0-0.conda"
    )
    out = s.scrub(text)
    for leaked in (
        "abcdef123456",
        "u:pw",
        "X-Amz-Signature",
        "hunter2secret",
        "jane.doe",
        "acme-internal",
        "jdoe",
        "cs_abcdefghijklmnop",
        "my-secret-pkg",
    ):
        assert leaked not in out, leaked
    assert "<channel:" in out and "<email:" in out and "<file:" in out
    # The admin can map a hash back.
    assert "acme-internal" in s.refs.values()


async def test_scrubbing_reaches_the_body(app, forge, clock):
    async with get_sessionmaker()() as session:
        session.add(User(subject="sub-1", email="jane.doe@example.com", username="janed"))
        ch = Channel(name="acme-private", storage_prefix="acme-private", private=True)
        session.add(ch)
        await session.flush()
        session.add(Package(channel_id=ch.id, name="secretlib"))
        session.add(Channel(name="public-stuff", storage_prefix="public-stuff", private=False))
        await session.commit()
    await _configure()

    _raise_in_reindex(
        f"upload by jane.doe@example.com (janed) with token {TOKEN} and Bearer cs_live_abcdef123 "
        "failed: /home/alice/acme-private/linux-64/secretlib-2.0-h123_0.conda "
        "not written to public-stuff"
    )
    await reporter.drain()

    assert len(forge.issues) == 1
    sent = forge.everything_posted()
    for leaked in (
        TOKEN,
        "jane.doe",
        "example.com",
        "janed",
        "cs_live_abcdef123",
        "alice",
        "acme-private",
        "secretlib",
        "h123_0.conda",
    ):
        assert leaked not in sent, leaked
    # Public names are fine, and the hashes are there to look up.
    assert "public-stuff" in sent
    assert "<channel:" in sent and "<file:" in sent and "<email:" in sent
    # The token travelled in the header only.
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in forge.requests)


# --- dedup ----------------------------------------------------------------


async def test_dedup_open_comment_reopen(app, forge, clock):
    await _configure()

    _raise_in_reindex("disk /x/y/z full, 3 left")
    await reporter.drain()
    assert len(forge.issues) == 1
    issue = forge.issues[1]
    assert any(lab.startswith("failure-fp:") for lab in issue["labels"])

    # A repeat within the hour: counted, not posted.
    clock.advance(minutes=5)
    _raise_in_reindex("disk /a/b/c full, 9 left")
    clock.advance(minutes=5)
    _raise_in_reindex("disk /q/r/s full, 1 left")
    await reporter.drain()
    assert len(forge.issues) == 1
    assert issue["comments"] == []

    # Once the hour has passed, the flush posts one comment with the count.
    clock.advance(hours=1)
    await reporter.drain()
    assert len(issue["comments"]) == 1
    assert "Seen 2 more times (total 3)" in issue["comments"][0]

    # Closed on the tracker, then it happens again: reopened, commented.
    issue["state"] = "closed"
    clock.advance(hours=2)
    _raise_in_reindex("disk /m/n/o full, 4 left")
    await reporter.drain()
    assert issue["state"] == "open"
    assert len(issue["comments"]) == 2
    assert "Reopened" in issue["comments"][1]
    assert len(forge.issues) == 1

    actions = [(p.action, p.outcome) for p in await _posts()]
    assert actions == [("open", "ok"), ("comment", "ok"), ("reopen", "ok")]


async def test_existing_issue_found_by_label(app, forge, clock):
    """A lost database row doesn't open a duplicate: the label finds the issue."""
    await _configure()
    _raise_in_reindex("same thing")
    await reporter.drain()
    async with get_sessionmaker()() as session:
        for row in (await session.execute(select(FailureFingerprint))).scalars():
            await session.delete(row)
        await session.commit()

    clock.advance(minutes=1)
    _raise_in_reindex("same thing")
    await reporter.drain()
    assert len(forge.issues) == 1
    assert len(forge.issues[1]["comments"]) == 1


# --- off switch -----------------------------------------------------------


async def test_off_switch_posts_nothing(app, forge, clock):
    await _configure(enabled=False)
    _raise_in_reindex("anything")
    await reporter.drain()
    assert forge.requests == []
    async with get_sessionmaker()() as session:
        assert (await session.execute(select(FailureFingerprint))).first() is None


async def test_off_by_default(app, forge, clock):
    # No configuration saved at all.
    await reporter.refresh_enabled()
    assert reporter.enabled is False
    _raise_in_reindex("anything")
    await reporter.drain()
    assert forge.requests == []


# --- rate limit -----------------------------------------------------------


async def test_rate_limit_on_new_issues(app, forge, clock):
    await _configure(max_new_issues_per_hour=2)

    def fail(i: int) -> None:
        try:
            raise ValueError("x")
        except ValueError as exc:
            report_exception(exc, kind="job", where=f"job-{chr(97 + i)}")

    for i in range(4):
        fail(i)
    await reporter.drain()
    assert len(forge.issues) == 2
    outcomes = [p.outcome for p in await _posts()]
    assert outcomes.count("ok") == 2
    assert outcomes.count("rate_limited") == 2

    # An hour later the held-back ones go out.
    clock.advance(hours=1, minutes=1)
    await reporter.drain()
    assert len(forge.issues) == 4


# --- retry ----------------------------------------------------------------


async def test_failed_post_is_recorded_and_retried_with_backoff(app, forge, clock):
    await _configure()
    forge.fail_with = 502
    _raise_in_reindex("flaky")
    await reporter.drain()
    assert forge.issues == {}
    posts = await _posts()
    assert [(p.action, p.outcome) for p in posts] == [("open", "error")]
    assert TOKEN not in (posts[0].error or "")

    # Still inside the backoff: no new attempt.
    n = len(forge.requests)
    clock.advance(seconds=30)
    await reporter.drain()
    assert len(forge.requests) == n

    forge.fail_with = None
    clock.advance(minutes=2)
    await reporter.drain()
    assert len(forge.issues) == 1


# --- requests -------------------------------------------------------------


async def test_unhandled_request_exception_is_reported(app, forge, clock, monkeypatch):
    from conda_server.api import channels as channels_api

    async def broken(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("database exploded")

    monkeypatch.setattr(channels_api, "visible_channel_or_404", broken)
    await _configure()

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as c:
        resp = await c.get("/api/channels/some-private-name")
    assert resp.status_code == 500

    await reporter.drain()
    assert len(forge.issues) == 1
    issue = forge.issues[1]
    assert "GET /api/channels/{name}" in issue["body"]
    assert "some-private-name" not in forge.everything_posted()


async def test_reporting_never_breaks_the_failing_work(app, forge, clock, monkeypatch):
    await _configure()

    def explode(*_a: Any, **_kw: Any) -> None:
        raise MemoryError("capture failed")

    monkeypatch.setattr(reporter_module, "shape_of", explode)
    _raise_in_reindex("whatever")  # must not raise


# --- Forgejo --------------------------------------------------------------


async def test_forgejo_resolves_and_creates_label_ids(app, forge, clock, monkeypatch):
    forge.forge = "forgejo"
    forge.labels = {"auto-reported": 7}
    monkeypatch.setenv("ISSUE_REPORT_ALLOWED_HOSTS", "git.example.org")
    await _configure(forge="forgejo", base_url=FORGEJO_URL)

    _raise_in_reindex("forgejo failure")
    await reporter.drain()
    assert len(forge.issues) == 1
    labels = forge.issues[1]["labels"]
    assert "auto-reported" in labels
    assert any(lab.startswith("failure-fp:") for lab in labels)
    assert all(r.url.host == "git.example.org" for r in forge.requests)
    assert all(r.headers["Authorization"] == f"token {TOKEN}" for r in forge.requests)


async def test_forgejo_host_must_be_allowed_by_the_operator(app, forge, clock, monkeypatch):
    monkeypatch.delenv("ISSUE_REPORT_ALLOWED_HOSTS", raising=False)
    await _configure(forge="forgejo", base_url="https://attacker.example.net")
    _raise_in_reindex("anything")
    await reporter.drain()
    assert forge.requests == []


# --- admin API ------------------------------------------------------------


async def _admin_cookie() -> dict[str, str]:
    async with get_sessionmaker()() as session:
        session.add(User(subject="ir-admin", email="admin@example.com", role="admin"))
        session.add(User(subject="ir-user", email="user@example.com", role="user"))
        await session.commit()
    return {"session": make_session_cookie("ir-admin")}


async def test_admin_api_never_echoes_the_token(app, client, forge, clock):
    cookies = await _admin_cookie()
    resp = await client.get("/api/admin/issue-reporting", cookies=cookies)
    assert resp.status_code == 200
    data = resp.json()
    assert data["enabled"] is False
    assert data["token_configured"] is True
    assert TOKEN not in resp.text

    resp = await client.put(
        "/api/admin/issue-reporting",
        json={"enabled": True, "forge": "github", "repo": "owner/tracker"},
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text
    assert TOKEN not in resp.text
    assert reporter.enabled is True

    resp = await client.post("/api/admin/issue-reporting/test", cookies=cookies)
    assert resp.status_code == 200
    assert TOKEN not in resp.text
    checks = {c["name"]: c["ok"] for c in resp.json()["checks"]}
    assert checks == {
        "token": True,
        "settings": True,
        "read repository": True,
        "issues enabled": True,
        "write issues": True,
        "label issues": True,
    }
    # The test posted nothing.
    assert forge.issues == {}

    forge.allow_write = False
    resp = await client.post("/api/admin/issue-reporting/test", cookies=cookies)
    assert resp.json()["ok"] is False

    resp = await client.get("/api/admin/issue-reporting/activity", cookies=cookies)
    assert resp.status_code == 200


async def test_admin_api_rejects_bad_settings(app, client, forge, clock, monkeypatch):
    cookies = await _admin_cookie()
    bad = [
        {"enabled": True, "forge": "github", "repo": "not a repo"},
        {"enabled": True, "forge": "forgejo", "repo": "o/r", "base_url": "http://git.example.org"},
        {"enabled": True, "forge": "forgejo", "repo": "o/r", "base_url": "https://u:p@h.example"},
        # Well-formed, but the operator hasn't allowed the host.
        {"enabled": True, "forge": "forgejo", "repo": "o/r", "base_url": "https://h.example"},
    ]
    for body in bad:
        resp = await client.put("/api/admin/issue-reporting", json=body, cookies=cookies)
        assert resp.status_code == 422, body

    monkeypatch.delenv("ISSUE_REPORT_TOKEN")
    resp = await client.put(
        "/api/admin/issue-reporting",
        json={"enabled": True, "forge": "github", "repo": "owner/tracker"},
        cookies=cookies,
    )
    assert resp.status_code == 422
    assert "ISSUE_REPORT_TOKEN" in resp.json()["detail"]


async def test_admin_api_is_admin_only(app, client, forge):
    await _admin_cookie()
    user = {"session": make_session_cookie("ir-user")}
    assert (await client.get("/api/admin/issue-reporting", cookies=user)).status_code == 403
    assert (
        await client.put("/api/admin/issue-reporting", json={}, cookies=user)
    ).status_code == 403
    assert (await client.post("/api/admin/issue-reporting/test", cookies=user)).status_code == 403


async def test_issue_links_from_the_forge_must_be_http(app, forge, clock, monkeypatch):
    """The panel renders the forge's issue URL as a link: never a script URL."""
    await _configure()
    original = forge._json
    monkeypatch.setattr(
        forge, "_json", lambda issue: {**original(issue), "html_url": "javascript:alert(1)"}
    )
    _raise_in_reindex("link check")
    await reporter.drain()
    posts = await _posts()
    assert posts[0].outcome == "ok"
    assert posts[0].issue_url is None


async def test_background_worker_posts_queued_failures(app, forge):
    """The lifespan's worker loop, not just drain(), picks failures up."""
    await _configure()
    task = asyncio.create_task(reporter.run())
    try:
        await asyncio.sleep(0.05)
        _raise_in_reindex("from the loop")
        for _ in range(100):
            if forge.issues:
                break
            await asyncio.sleep(0.02)
        assert len(forge.issues) == 1
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


@contextlib.asynccontextmanager
async def _worker(timeout: float = 5.0):
    """Run the worker; on exit cancel it and require that it ends in time."""
    task = asyncio.create_task(reporter.run())
    try:
        yield task
    finally:
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=timeout)
        assert done, "the cancelled worker did not end"
        assert task.cancelled()


async def _until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():
            await asyncio.sleep(0.001)


async def _rows() -> list[FailureFingerprint]:
    async with get_sessionmaker()() as session:
        return list((await session.execute(select(FailureFingerprint))).scalars())


def _failing(real: Callable[..., Any], times: int) -> tuple[Callable[..., Any], list[None]]:
    """``real``, but its first ``times`` calls raise a database error."""
    calls: list[None] = []

    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        calls.append(None)
        if len(calls) <= times:
            raise OperationalError("SELECT 1", {}, Exception("connection lost"))
        return await real(*args, **kwargs)

    return wrapper, calls


async def test_worker_cancelled_while_recording_a_post(app, forge, monkeypatch):
    """Cancelled between creating the issue and recording it: the worker
    records it, then ends. The next flush has nothing to post again."""
    recording = asyncio.Event()
    real = reporter_module.Reporter._record

    async def record(self: Any, *args: Any) -> None:
        recording.set()
        await asyncio.sleep(0)
        await real(self, *args)

    monkeypatch.setattr(reporter_module.Reporter, "_record", record)
    await _configure()
    async with _worker():
        await _until(lambda: reporter.enabled and reporter._queue is not None)
        _raise_in_reindex("cancelled while recording")
        await asyncio.wait_for(recording.wait(), 5)

    (row,) = await _rows()
    assert (row.issue_number, row.unreported_count) == (1, 0)
    await reporter.flush()
    assert len(forge.issues) == 1
    assert forge.issues[1]["comments"] == []


async def test_worker_ends_when_cleanup_fails_after_cancel(app, forge, monkeypatch):
    """A step that outlives the grace is cancelled; a database error in its
    cleanup must not replace the cancellation and keep the worker alive."""
    posting = asyncio.Event()

    async def stuck(self: Any, *_a: Any) -> None:
        posting.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise OperationalError("UPDATE x", {}, Exception("database is locked"))

    monkeypatch.setattr(reporter_module, "SHUTDOWN_GRACE", 0.05, raising=False)
    monkeypatch.setattr(reporter_module.Reporter, "_post", stuck)
    await _configure()
    async with _worker():
        await _until(lambda: reporter._queue is not None)
        _raise_in_reindex("stuck")
        await asyncio.wait_for(posting.wait(), 5)


async def test_worker_shutdown_is_bounded_when_the_database_hangs(app, forge, monkeypatch):
    """Not even a step that ignores its cancellation holds up the shutdown."""
    storing = asyncio.Event()
    release = asyncio.Event()

    async def hang(*_a: Any) -> None:
        storing.set()
        while not release.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await release.wait()

    monkeypatch.setattr(reporter_module, "SHUTDOWN_GRACE", 0.05, raising=False)
    monkeypatch.setattr(reporter_module, "load_config", hang)
    reporter.enabled = True
    try:
        async with _worker():
            await asyncio.wait_for(storing.wait(), 5)
            _raise_in_reindex("queued")
    finally:
        release.set()


async def test_worker_survives_a_database_error_at_startup(app, forge, monkeypatch):
    await _configure()
    reporter.enabled = False
    flaky, _ = _failing(reporter_module.load_config, times=1)
    monkeypatch.setattr(reporter_module, "load_config", flaky)
    monkeypatch.setattr(reporter_module, "STARTUP_RETRY", 0, raising=False)
    async with _worker() as task:
        await _until(lambda: reporter.enabled or task.done())
        assert not task.done()
        _raise_in_reindex("after the error")
        await _until(lambda: bool(forge.issues))


async def test_worker_retries_storing_a_failure(app, forge, monkeypatch):
    await _configure()
    monkeypatch.setattr(reporter_module, "STORE_RETRY_DELAYS", (0, 0), raising=False)
    async with _worker():
        await _until(lambda: reporter._queue is not None)
        flaky, calls = _failing(reporter_module.load_config, times=2)
        monkeypatch.setattr(reporter_module, "load_config", flaky)
        _raise_in_reindex("stored on the third attempt")
        await _until(lambda: len(calls) >= 3)
    (row,) = await _rows()
    assert row.total_count == 1
    assert reporter.dropped == 0


async def test_worker_drops_a_failure_that_can_never_be_stored(app, forge, monkeypatch):
    """Retries are bounded, and the failure behind it still gets through."""
    real = reporter_module.fingerprint
    attempts: list[None] = []

    def poisoned(shape: Any, *, where: str) -> str:
        if "poison" in shape.message:
            attempts.append(None)
            raise ValueError("can't be stored")
        return real(shape, where=where)

    monkeypatch.setattr(reporter_module, "fingerprint", poisoned)
    monkeypatch.setattr(reporter_module, "STORE_RETRY_DELAYS", (0, 0), raising=False)
    await _configure()
    async with _worker():
        await _until(lambda: reporter._queue is not None)
        _raise_in_reindex("poison")
        _raise_in_reindex("harmless")
        await _until(lambda: bool(forge.issues))
    assert len(attempts) == 3
    assert reporter.dropped == 1
    assert len(await _rows()) == 1


async def test_worker_does_not_recount_after_an_error_past_the_commit(app, forge, monkeypatch):
    real = reporter_module.Reporter._store
    calls: list[None] = []

    async def store(self: Any, failure: Any) -> Any:
        await real(self, failure)
        calls.append(None)
        raise OperationalError("ROLLBACK", {}, Exception("connection lost"))

    monkeypatch.setattr(reporter_module.Reporter, "_store", store)
    monkeypatch.setattr(reporter_module, "STORE_RETRY_DELAYS", (0, 0))
    await _configure()
    async with _worker():
        await _until(lambda: reporter._queue is not None)
        _raise_in_reindex("stored once")
        await _until(lambda: bool(calls) and reporter._unsaved is None)
    assert len(calls) == 1
    assert (await _rows())[0].total_count == 1


async def test_worker_stores_queued_failures_when_cancelled(app, forge, monkeypatch):
    """Cancelled while it waits to retry one failure, with another queued:
    both are stored, and posted by the next flush."""
    await _configure()
    async with _worker():
        await _until(lambda: reporter._queue is not None)
        flaky, calls = _failing(reporter_module.load_config, times=1)
        monkeypatch.setattr(reporter_module, "load_config", flaky)
        _raise_in_reindex("first")
        await _until(lambda: bool(calls))
        _raise_in_reindex("second")
        try:
            raise ValueError("third")
        except ValueError as exc:
            report_exception(exc, kind="job", where="job-a")
    assert forge.issues == {}
    assert sum(r.total_count for r in await _rows()) == 3
    await reporter.flush()
    assert len(forge.issues) == len(await _rows())


async def test_background_reindex_failure_is_reported(app, forge, clock, monkeypatch):
    """The BackgroundTasks reindex wrapper swallows errors: it must report them."""
    from conda_server.api import channels as channels_api

    async def broken(*_a: Any, **_kw: Any) -> None:
        raise RuntimeError("index write failed")

    monkeypatch.setattr(channels_api, "run_reindex_by_name", broken)
    await _configure()
    async with get_sessionmaker()() as session:
        session.add(Channel(name="whatever", storage_prefix="whatever"))
        await session.commit()
    await channels_api._reindex_background("whatever")  # must not raise
    await reporter.drain()
    assert len(forge.issues) == 1
    assert "`reindex`" in forge.issues[1]["body"]
