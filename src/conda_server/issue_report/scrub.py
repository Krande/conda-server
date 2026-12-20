"""Scrub a failure report before it leaves the server.

The tracker may be public, so what reaches it must carry no tokens,
credentials, cookies, headers, user names or e-mails, and no user
content: package and channel names of private channels and uploaded
file names. Values the admin may want to trace are replaced by a short
keyed hash (``<channel:3f9a0c1d2e>``) rather than dropped; the mapping
is written to conda-server's own log at the time of posting, where only
the operator can read it.

The hash is an HMAC keyed by the server's session secret, not a bare
digest: a bare hash of a short channel name can be reversed by trying
likely names, which would defeat the point.

The approach is deny-by-default where it can be: generic patterns catch
whole classes (e-mails, URL credentials and query strings, header
values, ``key=value`` secrets, bearer tokens, archive file names, long
opaque strings), and a list of known sensitive values loaded from the
database catches the names no pattern can recognise. Over-scrubbing is
the acceptable failure mode.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

REDACTED = "<redacted>"


def ref_hash(key: bytes, kind: str, value: str) -> str:
    """Short keyed hash of ``value``: 10 hex chars, stable for a given key."""
    return hmac.new(key, f"{kind}\x00{value}".encode(), hashlib.sha256).hexdigest()[:10]


@dataclass
class Scrubber:
    """Scrubs text, remembering which hashes it handed out.

    ``secrets`` are literal values (configured passwords, the tracker
    token) replaced wherever they appear. ``names`` maps a kind
    (``user``, ``channel``, ``package``) to values of that kind to hash.
    """

    key: bytes
    secrets: Iterable[str] = ()
    names: Mapping[str, Iterable[str]] = field(default_factory=dict)
    #: ``(kind, hash) -> original`` for every value this scrubber hashed;
    #: the reporter logs it locally so the admin can look hashes up.
    refs: dict[tuple[str, str], str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        secrets = sorted({s for s in self.secrets if s and len(s) >= 4}, key=len, reverse=True)
        self._secret_re = re.compile("|".join(re.escape(s) for s in secrets)) if secrets else None
        self._name_kind: dict[str, str] = {}
        for kind, values in self.names.items():
            for v in values:
                v = (v or "").strip()
                # Longest-first alternation below; a name seen under two
                # kinds keeps the first.
                if v and v not in self._name_kind:
                    self._name_kind[v] = kind
        ordered = sorted(self._name_kind, key=len, reverse=True)
        self._names_re = (
            re.compile(
                r"(?<![A-Za-z0-9_])(?:"
                + "|".join(re.escape(n) for n in ordered)
                + r")(?![A-Za-z0-9_])",
                re.IGNORECASE,
            )
            if ordered
            else None
        )
        self._names_lower = {n.lower(): k for n, k in self._name_kind.items()}

    def _ref(self, kind: str, value: str) -> str:
        h = ref_hash(self.key, kind, value)
        self.refs.setdefault((kind, h), value)
        return f"<{kind}:{h}>"

    def scrub(self, text: str | None) -> str:
        if not text:
            return ""
        out = text
        if self._secret_re is not None:
            out = self._secret_re.sub(REDACTED, out)
        for pattern, repl in _STATIC:
            out = pattern.sub(repl, out)
        out = _EMAIL.sub(lambda m: self._ref("email", m.group(0).lower()), out)
        out = _ARCHIVE.sub(lambda m: self._ref("file", m.group(0)), out)
        if self._names_re is not None:
            out = self._names_re.sub(
                lambda m: self._ref(self._names_lower.get(m.group(0).lower(), "name"), m.group(0)),
                out,
            )
        out = _OPAQUE.sub(_opaque_repl, out)
        return out


_HEADER_NAMES = (
    r"authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token"
    r"|x-amz-security-token|x-ms-[\w-]*sig[\w-]*"
)
_SECRET_KEYS = (
    r"[\w.-]*(?:token|secret|passw(?:or)?d|passwd|pwd|api[_-]?key|access[_-]?key|private[_-]?key"
    r"|credential|signature|sig|session|cookie|auth)[\w.-]*"
)

_STATIC: tuple[tuple[re.Pattern[str], str], ...] = (
    # SQLAlchemy appends bound parameters to its error messages: user data.
    (re.compile(r"\[parameters: .*?\](?=\s*(?:\(|$|\n))", re.DOTALL), "[parameters: <redacted>]"),
    # Header lines and header-ish dict entries.
    (re.compile(rf"(?im)^(\s*(?:{_HEADER_NAMES})\s*:).*$"), r"\1 " + REDACTED),
    (
        re.compile(rf"(?i)(['\"](?:{_HEADER_NAMES})['\"]\s*[:,]\s*)(['\"]).*?(?<!\\)\2"),
        r"\1\2" + REDACTED + r"\2",
    ),
    # Credentials embedded in URLs: scheme://user:pass@host, scheme://user@host.
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@'\"]+@"), r"\1<credentials>@"),
    # Query strings: presigned URLs carry signatures, others carry tokens.
    (re.compile(r"(\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s?#'\"]*)\?[^\s#'\"]*"), r"\1?<query>"),
    # Auth schemes followed by a credential.
    (
        re.compile(r"(?i)\b(bearer|basic|token|digest)(\s+)[A-Za-z0-9._~+/=-]{6,}"),
        r"\1\2" + REDACTED,
    ),
    # key=value / key: value / "key": "value" where the key names a secret.
    (
        re.compile(rf"(?i)(['\"]?\b{_SECRET_KEYS}['\"]?\s*[=:]\s*)(['\"]?)[^\s'\",;&)}}\]]+\2"),
        r"\1\2" + REDACTED + r"\2",
    ),
    # Recognisable token formats.
    (re.compile(r"\bcs_[A-Za-z0-9_-]{6,}"), REDACTED),  # conda-server API tokens
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*"), REDACTED),
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL
        ),
        REDACTED,
    ),
    # Home directories name the user the process runs as.
    (re.compile(r"(?i)(/home/|/Users/|[A-Z]:\\Users\\)[^/\\\s'\"]+"), r"\1<user>"),
)

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# Package archive names: what an upload or import calls its file.
_ARCHIVE = re.compile(r"[\w.+!-]+\.(?:conda|tar\.bz2)\b")
# Long opaque strings mixing letters and digits: keys, signatures,
# session ids. Placeholders produced above never match (too short).
_OPAQUE = re.compile(r"(?<![\w-])[A-Za-z0-9_+/=-]{32,}(?![\w-])")


def _opaque_repl(m: re.Match[str]) -> str:
    s = m.group(0)
    if re.search(r"[A-Za-z]", s) and re.search(r"\d", s):
        return REDACTED
    return s


def tidy_paths(text: str) -> str:
    """Shorten environment paths in a traceback to the part that matters:
    ``.../site-packages/sqlalchemy/...`` and ``.../conda_server/...``."""
    text = re.sub(r"[^\s\"']*/(site-packages|dist-packages)/", r".../\1/", text)
    return re.sub(r"[^\s\"']*/(?=conda_server/)", ".../", text)
