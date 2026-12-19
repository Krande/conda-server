"""A small async client for the GitHub and Forgejo issue APIs.

Both forges serve ``/repos/{owner}/{name}/issues`` with the same shape
for what is used here, so one class covers both; the differences are
the auth header, pagination, and labels — Forgejo writes labels by id,
so names are resolved (and missing labels created) first.

Calls made:

* ``GET  /repos/{repo}`` — the connection test, and permissions.
* ``GET  /repos/{repo}/issues?labels=..&state=all`` — find an issue by
  its fingerprint label when the database doesn't know it.
* ``GET  /repos/{repo}/issues/{n}`` — is it still open?
* ``POST /repos/{repo}/issues`` — open one.
* ``POST /repos/{repo}/issues/{n}/comments`` — a repeat.
* ``PATCH /repos/{repo}/issues/{n}`` — reopen.
* ``GET/POST /repos/{repo}/labels`` — Forgejo label ids.

Every URL is the validated base joined with fixed path templates whose
variable parts are quoted. Redirects are not followed: the token goes to
the configured host and nowhere else.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx

Forge = Literal["github", "forgejo"]
FORGES: tuple[Forge, ...] = ("github", "forgejo")
GITHUB_API = "https://api.github.com"

_REPO_RE = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
# scheme://host[:port][/path], nothing else: no user info, query or fragment.
_BASE_RE = re.compile(
    r"(?i)https://[a-z0-9-]{1,63}(?:\.[a-z0-9-]{1,63}){0,30}(?::[0-9]{1,5})?(?:/[a-z0-9._~-]{1,100}){0,10}/?"
)
_LABEL_COLOR = "ededed"
_PAGE = 50
_MAX_PAGES = 20


class IssueClientError(RuntimeError):
    """A failed forge call. ``status`` is the HTTP status, if there was one."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.status is None or self.status == 429 or self.status >= 500


def repo_problem(repo: str) -> str | None:
    raw = (repo or "").strip()
    if not _REPO_RE.fullmatch(raw) or any(p in (".", "..") for p in raw.split("/")):
        return "repository must be 'owner/name' (letters, digits, '_', '.', '-')"
    return None


def base_url_problem(base_url: str) -> str | None:
    """What's wrong with a Forgejo API root, or ``None``. HTTPS only: the
    token travels with every request."""
    raw = (base_url or "").strip()
    if not _BASE_RE.fullmatch(raw):
        return "base URL must be https://host[:port][/path] (no credentials, query or fragment)"
    parts = urlsplit(raw)
    try:
        port = parts.port
    except ValueError:
        return "base URL has an invalid port"
    if port is not None and not 0 < port < 65536:
        return "base URL has an invalid port"
    if any(seg in (".", "..") for seg in parts.path.split("/")):
        return "base URL path must not contain '.' or '..'"
    return None


def host_of(base_url: str) -> str:
    return (urlsplit(base_url).hostname or "").lower()


def api_root(forge: Forge, base_url: str | None) -> str:
    """The API root requests go to. GitHub is always api.github.com.
    Forgejo takes the instance URL with or without ``/api/v1``."""
    if forge == "github":
        return GITHUB_API
    base = (base_url or "").strip().rstrip("/")
    if not base.endswith("/api/v1"):
        base += "/api/v1"
    return base


@dataclass
class Issue:
    number: int
    state: str
    html_url: str | None
    labels: list[str]


def _web_url(value: Any) -> str | None:
    """An issue link from the forge, kept only if it is plain http(s): the
    admin panel renders it as a link."""
    if not isinstance(value, str) or len(value) > 512:
        return None
    return value if re.fullmatch(r"https?://[^\s\"'<>]+", value) else None


def _issue(d: dict[str, Any]) -> Issue:
    return Issue(
        number=int(d.get("number") or 0),
        state=str(d.get("state") or ""),
        html_url=_web_url(d.get("html_url")),
        labels=[
            (lab.get("name") if isinstance(lab, dict) else str(lab)) or ""
            for lab in (d.get("labels") or [])
        ],
    )


class IssueClient:
    def __init__(
        self,
        *,
        forge: Forge,
        repo: str,
        token: str,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ):
        if forge not in FORGES:
            raise ValueError(f"unknown forge {forge!r}")
        if problem := repo_problem(repo):
            raise ValueError(problem)
        if forge == "forgejo" and (problem := base_url_problem(base_url or "")):
            raise ValueError(problem)
        self.forge: Forge = forge
        self._root = api_root(forge, base_url)
        self._repo = repo.strip()
        self._token = token
        self._transport = transport
        self._timeout = httpx.Timeout(timeout)
        self._label_cache: dict[str, int] | None = None

    # -- plumbing ----------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if self.forge == "github":
            return {
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "conda-server-issue-reporter",
            }
        return {
            "Authorization": f"token {self._token}",
            "Accept": "application/json",
            "User-Agent": "conda-server-issue-reporter",
        }

    def _url(self, *suffix: str | int) -> str:
        owner, name = self._repo.split("/", 1)
        parts = [quote(owner, safe=""), quote(name, safe="")]
        for p in suffix:
            parts.append(str(int(p)) if isinstance(p, int) else quote(p, safe=""))
        return f"{self._root}/repos/" + "/".join(parts)

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        async with httpx.AsyncClient(
            timeout=self._timeout, transport=self._transport, follow_redirects=False
        ) as client:
            try:
                r = await client.request(method, url, headers=self._headers(), **kwargs)
            except httpx.HTTPError as exc:
                raise IssueClientError(f"{method} {url}: {type(exc).__name__}") from exc
        if r.status_code >= 300:
            raise IssueClientError(
                f"{method} {url} → {r.status_code}: {_short(r)}", status=r.status_code
            )
        return r

    # -- issues ------------------------------------------------------------

    async def get_repo(self) -> dict[str, Any]:
        data = (await self._request("GET", self._url())).json()
        return data if isinstance(data, dict) else {}

    async def find_by_label(self, label: str) -> Issue | None:
        params: dict[str, Any] = {"labels": label, "state": "all"}
        if self.forge == "forgejo":
            params["type"] = "issues"
        for page in range(1, _MAX_PAGES + 1):
            if self.forge == "github":
                params.update(per_page=_PAGE, page=page)
            else:
                params.update(limit=_PAGE, page=page)
            batch = (await self._request("GET", self._url("issues"), params=params)).json() or []
            for d in batch:
                if d.get("pull_request"):
                    continue
                issue = _issue(d)
                # Forgejo drops an unknown label from the filter instead of
                # matching nothing: check the label ourselves.
                if label in issue.labels:
                    return issue
            if len(batch) < _PAGE:
                return None
        return None

    async def get_issue(self, number: int) -> Issue:
        return _issue((await self._request("GET", self._url("issues", number))).json())

    async def create_issue(self, *, title: str, body: str, labels: Iterable[str]) -> Issue:
        names = list(labels)
        label_field: list[Any] = await self._label_ids(names) if self.forge == "forgejo" else names
        r = await self._request(
            "POST", self._url("issues"), json={"title": title, "body": body, "labels": label_field}
        )
        return _issue(r.json())

    async def comment(self, number: int, *, body: str) -> None:
        await self._request("POST", self._url("issues", number, "comments"), json={"body": body})

    async def reopen(self, number: int) -> None:
        await self._request("PATCH", self._url("issues", number), json={"state": "open"})

    async def probe_issue_write(self) -> bool:
        """Whether the token may create issues, without creating one.

        Sends an issue with no title. Both forges check the caller's
        permission before validating the payload, so a token that may
        write issues gets 422 (invalid payload) and one that may not
        gets 401/403/404. Nothing is created either way.
        """
        try:
            await self._request("POST", self._url("issues"), json={"body": ""})
        except IssueClientError as exc:
            if exc.status == 422:
                return True
            if exc.status in (401, 403, 404):
                return False
            raise
        # A 2xx would mean the forge accepted an untitled issue; it
        # doesn't, but if it ever did, the answer is still "can write".
        return True

    # -- Forgejo labels ----------------------------------------------------

    async def _load_labels(self) -> dict[str, int]:
        ids: dict[str, int] = {}
        for page in range(1, _MAX_PAGES + 1):
            r = await self._request(
                "GET", self._url("labels"), params={"page": page, "limit": _PAGE}
            )
            batch = r.json() or []
            for d in batch:
                if d.get("name") is not None and d.get("id") is not None:
                    ids.setdefault(d["name"], int(d["id"]))
            if len(batch) < _PAGE:
                break
        self._label_cache = ids
        return ids

    async def _label_ids(self, names: Iterable[str]) -> list[int]:
        ids = self._label_cache if self._label_cache is not None else await self._load_labels()
        out: list[int] = []
        for name in dict.fromkeys(names):
            if name not in ids:
                try:
                    r = await self._request(
                        "POST", self._url("labels"), json={"name": name, "color": _LABEL_COLOR}
                    )
                    ids[name] = int(r.json()["id"])
                except IssueClientError as exc:
                    # Created by someone else since we listed.
                    if exc.status not in (409, 422):
                        raise
                    ids = await self._load_labels()
                    if name not in ids:
                        raise
            out.append(ids[name])
        return out


def _short(r: httpx.Response) -> str:
    try:
        data = r.json()
        msg = data.get("message") if isinstance(data, dict) else None
    except ValueError:
        msg = None
    return (msg or r.text or "")[:300]
