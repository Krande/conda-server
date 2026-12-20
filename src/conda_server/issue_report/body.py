"""Issue title, body and comment text. Pure formatting: everything
passed in has already been scrubbed."""

from __future__ import annotations

import os
from datetime import datetime

from conda_server import __version__

MESSAGE_MAX = 2_000
TRACEBACK_MAX = 12_000
BODY_MAX = 20_000
TITLE_MAX = 160

LOOKUP_NOTE = (
    "Values shown as `<kind:hash>` were removed before posting; the operator can "
    "map them back with the `issue_report.refs` event in conda-server's log."
)


def version_line() -> str:
    sha = os.getenv("CONDA_SERVER_GIT_SHA", "unknown")
    return f"{__version__} (commit {sha[:12]})"


def _fence(text: str) -> str:
    # Keep the payload inside its code block.
    return text.replace("```", "`\u200b``")


def _cap_head(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n… (truncated)"


def _cap_tail(text: str, limit: int) -> str:
    # The end of a traceback is where the failure is.
    return text if len(text) <= limit else "… (truncated)\n" + text[-limit:]


def _when(dt: datetime | None) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S UTC") if dt else "unknown"


def issue_title(*, error_type: str, message: str, where: str) -> str:
    short_type = error_type.rsplit(".", 1)[-1]
    first = (message.strip().splitlines() or [""])[0]
    title = f"[failure] {short_type} in {where}"
    if first:
        title += f": {first}"
    return title if len(title) <= TITLE_MAX else title[: TITLE_MAX - 1] + "…"


def issue_body(
    *,
    fingerprint: str,
    kind: str,
    where: str,
    error_type: str,
    message: str,
    traceback: str,
    first_seen: datetime | None,
    last_seen: datetime | None,
    count: int,
) -> str:
    body = "\n".join(
        [
            f"Reported automatically by conda-server for a failure in `{where}`.",
            "",
            f"**Error:** `{error_type}`",
            "",
            "```",
            _fence(_cap_head(message, MESSAGE_MAX)),
            "```",
            "",
            "| | |",
            "|---|---|",
            f"| What | {kind} — `{where}` |",
            f"| conda-server | {version_line()} |",
            f"| First seen | {_when(first_seen)} |",
            f"| Last seen | {_when(last_seen)} |",
            f"| Occurrences | {count} |",
            f"| Fingerprint | `{fingerprint}` |",
            "",
            "<details><summary>Traceback</summary>",
            "",
            "```",
            _fence(_cap_tail(traceback, TRACEBACK_MAX)),
            "```",
            "",
            "</details>",
            "",
            LOOKUP_NOTE,
        ]
    )
    return _cap_head(body, BODY_MAX)


def comment_body(
    *,
    new_count: int,
    total: int,
    last_seen: datetime | None,
    message: str,
    reopened: bool,
) -> str:
    lines = []
    if reopened:
        lines += ["Reopened: this failure happened again.", ""]
    times = "time" if new_count == 1 else "times"
    lines += [
        f"Seen {new_count} more {times} (total {total}), most recently {_when(last_seen)}, "
        f"on conda-server {version_line()}.",
        "",
        "Latest message:",
        "",
        "```",
        _fence(_cap_head(message, MESSAGE_MAX)),
        "```",
    ]
    return _cap_head("\n".join(lines), BODY_MAX)
