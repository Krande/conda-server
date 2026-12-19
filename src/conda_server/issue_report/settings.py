"""Issue-reporting configuration.

Split by who is allowed to set what:

* The **admin panel** (stored in ``app_settings``): on/off, which forge,
  the Forgejo URL, the repository, the hourly cap on new issues.
* The **operator** (environment, never the database, never echoed):
  the token, ``ISSUE_REPORT_TOKEN`` or a file named by
  ``ISSUE_REPORT_TOKEN_FILE`` (a mounted secret); and
  ``ISSUE_REPORT_ALLOWED_HOSTS``, the Forgejo hosts the token may be
  sent to. Without the allow-list, anyone who can edit the panel could
  point the base URL at a server of their own and receive the token.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from conda_server.issue_report.client import Forge, base_url_problem, host_of, repo_problem
from conda_server.models import AppSetting

SETTINGS_KEY = "issue_reporting"
TOKEN_ENV = "ISSUE_REPORT_TOKEN"
TOKEN_FILE_ENV = "ISSUE_REPORT_TOKEN_FILE"
ALLOWED_HOSTS_ENV = "ISSUE_REPORT_ALLOWED_HOSTS"


class IssueReportConfig(BaseModel):
    enabled: bool = False
    forge: Forge = "github"
    base_url: str | None = None
    repo: str | None = None
    max_new_issues_per_hour: int = Field(default=10, ge=1, le=100)

    @property
    def target(self) -> str:
        """Identifies the tracker; an issue number only means something here."""
        where = "github" if self.forge == "github" else (self.base_url or "").rstrip("/")
        return f"{self.forge}:{where}:{self.repo or ''}"


def read_token() -> str | None:
    """The tracker token from the environment, or ``None``."""
    token = os.environ.get(TOKEN_ENV, "").strip()
    if token:
        return token
    path = os.environ.get(TOKEN_FILE_ENV, "").strip()
    if path:
        try:
            token = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return token or None
    return None


def allowed_hosts() -> set[str]:
    raw = os.environ.get(ALLOWED_HOSTS_ENV, "")
    return {h.strip().lower() for h in raw.split(",") if h.strip()}


def config_problem(cfg: IssueReportConfig) -> str | None:
    """Why ``cfg`` can't be used to post, or ``None``."""
    if not cfg.repo:
        return "no repository configured"
    if problem := repo_problem(cfg.repo):
        return problem
    if cfg.forge == "forgejo":
        if problem := base_url_problem(cfg.base_url or ""):
            return problem
        host = host_of(cfg.base_url or "")
        if host not in allowed_hosts():
            return (
                f"host {host!r} is not in {ALLOWED_HOSTS_ENV}; the operator must list it "
                "before the token is sent there"
            )
    return None


async def load_config(session: AsyncSession) -> IssueReportConfig:
    row = await session.get(AppSetting, SETTINGS_KEY)
    if row is None:
        return IssueReportConfig()
    try:
        return IssueReportConfig.model_validate(row.value or {})
    except ValueError:
        # A stored value this version can't read: off, rather than a crash.
        return IssueReportConfig()


async def save_config(session: AsyncSession, cfg: IssueReportConfig) -> None:
    """Store ``cfg``. Caller commits."""
    value: dict[str, Any] = cfg.model_dump()
    row = await session.get(AppSetting, SETTINGS_KEY)
    if row is None:
        session.add(AppSetting(key=SETTINGS_KEY, value=value))
    else:
        row.value = value
