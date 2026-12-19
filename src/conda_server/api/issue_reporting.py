"""Admin endpoints for issue reporting: settings, connection test, outcomes.

The token never passes through here in either direction: it is read
from the environment by the reporter, and responses only say whether
one is set.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from conda_server import audit
from conda_server.auth import require_admin
from conda_server.db import SessionDep
from conda_server.issue_report.client import (
    Forge,
    IssueClientError,
    base_url_problem,
    repo_problem,
)
from conda_server.issue_report.reporter import reporter
from conda_server.issue_report.scrub import REDACTED
from conda_server.issue_report.settings import (
    ALLOWED_HOSTS_ENV,
    TOKEN_ENV,
    IssueReportConfig,
    allowed_hosts,
    config_problem,
    load_config,
    read_token,
    save_config,
)
from conda_server.models import FailureFingerprint, IssueReportPost, User

router = APIRouter(prefix="/admin/issue-reporting", tags=["admin"])

AdminDep = Annotated[User, Depends(require_admin)]


class IssueReportingIn(BaseModel):
    enabled: bool = False
    forge: Forge = "github"
    base_url: str | None = None
    repo: str | None = None
    max_new_issues_per_hour: int = Field(default=10, ge=1, le=100)


class IssueReportingOut(IssueReportingIn):
    token_configured: bool
    token_env: str
    allowed_hosts: list[str]
    allowed_hosts_env: str
    #: Why posting can't happen with this configuration, if it can't.
    problem: str | None
    dropped: int


def _out(cfg: IssueReportConfig) -> IssueReportingOut:
    token = read_token()
    problem = config_problem(cfg)
    if problem is None and token is None:
        problem = f"no token: set {TOKEN_ENV} in the server's environment"
    return IssueReportingOut(
        **cfg.model_dump(),
        token_configured=token is not None,
        token_env=TOKEN_ENV,
        allowed_hosts=sorted(allowed_hosts()),
        allowed_hosts_env=ALLOWED_HOSTS_ENV,
        problem=problem,
        dropped=reporter.dropped,
    )


def _to_config(body: IssueReportingIn) -> IssueReportConfig:
    base_url = (body.base_url or "").strip() or None
    repo = (body.repo or "").strip() or None
    if repo and (problem := repo_problem(repo)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=problem)
    if body.forge == "forgejo" and base_url and (problem := base_url_problem(base_url)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=problem)
    return IssueReportConfig(
        enabled=body.enabled,
        forge=body.forge,
        base_url=base_url if body.forge == "forgejo" else None,
        repo=repo,
        max_new_issues_per_hour=body.max_new_issues_per_hour,
    )


@router.get("", response_model=IssueReportingOut)
async def get_issue_reporting(session: SessionDep, _admin: AdminDep) -> IssueReportingOut:
    return _out(await load_config(session))


@router.put("", response_model=IssueReportingOut)
async def put_issue_reporting(
    body: IssueReportingIn, session: SessionDep, admin: AdminDep
) -> IssueReportingOut:
    cfg = _to_config(body)
    if cfg.enabled:
        if problem := config_problem(cfg):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=problem)
        if read_token() is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"no token: set {TOKEN_ENV} in the server's environment first",
            )
    await save_config(session, cfg)
    await audit.record(
        session,
        admin,
        "settings.issue_reporting",
        target=cfg.repo,
        meta={"enabled": cfg.enabled, "forge": cfg.forge, "base_url": cfg.base_url},
    )
    await session.commit()
    reporter.enabled = cfg.enabled
    return _out(cfg)


class Check(BaseModel):
    name: str
    ok: bool
    detail: str | None = None


class TestResult(BaseModel):
    ok: bool
    checks: list[Check]


@router.post("/test", response_model=TestResult)
async def test_issue_reporting(
    _admin: AdminDep,
    session: SessionDep,
    body: IssueReportingIn | None = None,
) -> TestResult:
    """Check the token can read the repository and write issues. Posts nothing.

    Tests the submitted settings if given (so they can be tried before
    saving), the saved ones otherwise.
    """
    cfg = _to_config(body) if body is not None else await load_config(session)
    checks: list[Check] = []
    token = read_token()
    checks.append(
        Check(
            name="token",
            ok=token is not None,
            detail=None if token else f"{TOKEN_ENV} is not set in the server's environment",
        )
    )
    problem = config_problem(cfg)
    checks.append(Check(name="settings", ok=problem is None, detail=problem))
    if token is None or problem is not None:
        return TestResult(ok=False, checks=checks)

    def _err(exc: Exception) -> str:
        return str(exc).replace(token, REDACTED)[:500]

    client = reporter.client_factory(cfg, token)
    try:
        repo: dict[str, Any] = await client.get_repo()
    except IssueClientError as exc:
        checks.append(Check(name="read repository", ok=False, detail=_err(exc)))
        return TestResult(ok=False, checks=checks)
    visibility = "private" if repo.get("private") else "public: reports will be visible to anyone"
    checks.append(Check(name="read repository", ok=True, detail=visibility))
    has_issues = repo.get("has_issues", True) is not False
    checks.append(
        Check(
            name="issues enabled",
            ok=has_issues,
            detail=None if has_issues else "the repository has issues turned off",
        )
    )
    try:
        can_write = await client.probe_issue_write()
        checks.append(
            Check(
                name="write issues",
                ok=can_write,
                detail=None if can_write else "the token may not create issues",
            )
        )
    except IssueClientError as exc:
        checks.append(Check(name="write issues", ok=False, detail=_err(exc)))
    perms = repo.get("permissions") or {}
    can_label = any(perms.get(k) for k in ("admin", "maintain", "push", "triage"))
    checks.append(
        Check(
            name="label issues",
            ok=can_label,
            detail=None
            if can_label
            else "the account needs triage or write access, or new issues lose their labels",
        )
    )
    return TestResult(ok=all(c.ok for c in checks), checks=checks)


class PostOut(BaseModel):
    id: int
    fingerprint: str
    action: str
    outcome: str
    issue_number: int | None
    issue_url: str | None
    error: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class FingerprintOut(BaseModel):
    fingerprint: str
    kind: str
    where: str
    error_type: str
    first_seen: datetime
    last_seen: datetime
    total_count: int
    unreported_count: int
    issue_number: int | None
    issue_url: str | None
    last_posted_at: datetime | None
    next_attempt_at: datetime | None

    model_config = {"from_attributes": True}


class ActivityOut(BaseModel):
    posts: list[PostOut]
    fingerprints: list[FingerprintOut]


@router.get("/activity", response_model=ActivityOut)
async def issue_reporting_activity(session: SessionDep, _admin: AdminDep) -> ActivityOut:
    posts = (
        await session.execute(
            select(IssueReportPost).order_by(IssueReportPost.created_at.desc()).limit(50)
        )
    ).scalars()
    fps = (
        await session.execute(
            select(FailureFingerprint).order_by(FailureFingerprint.last_seen.desc()).limit(50)
        )
    ).scalars()
    return ActivityOut(
        posts=[PostOut.model_validate(p) for p in posts],
        fingerprints=[FingerprintOut.model_validate(f) for f in fps],
    )
