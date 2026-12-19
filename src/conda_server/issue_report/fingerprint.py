"""Reduce a failure to a fingerprint that survives noise.

Two failures with the same root cause should produce the same hash even
when they happened in different channels, to different files, at
different times, on different versions with shifted line numbers. So
the hash is taken over:

* the exception type,
* the message with its volatile parts replaced by placeholders, and
* the stack as ``module:function`` pairs — no line numbers, no
  absolute paths.

Everything here is pure: no I/O, no clock.
"""

from __future__ import annotations

import hashlib
import re
import traceback
from dataclasses import dataclass

#: Bumped when the normalisation changes in a way that would re-key
#: existing failures; part of the hashed text so old and new hashes
#: never collide by accident.
FINGERPRINT_VERSION = 1

# Order matters: timestamps contain digits and colons, UUIDs contain hex
# runs, paths contain digits — the specific patterns run before the
# generic number pattern swallows their pieces.
_VOLATILE: tuple[tuple[re.Pattern[str], str], ...] = (
    # ISO-8601 / RFC-3339 timestamps and plain dates.
    (
        re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?"),
        "<ts>",
    ),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<date>"),
    (re.compile(r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b"), "<uuid>"),
    # Quoted values are almost always data (a channel, a key, a file).
    (re.compile(r"'[^'\n]{0,300}'"), "'<s>'"),
    (re.compile(r'"[^"\n]{0,300}"'), '"<s>"'),
    # URLs, then file paths and storage keys (two or more segments).
    (re.compile(r"\b[a-zA-Z][a-zA-Z0-9+.-]*://\S+"), "<url>"),
    (re.compile(r"(?:[A-Za-z]:)?[\w.~+-]*(?:[/\\][\w.~+-]+){2,}[/\\]?"), "<path>"),
    (re.compile(r"\b0x[0-9a-fA-F]+\b"), "<addr>"),
    (re.compile(r"\b[0-9a-fA-F]{8,}\b"), "<hex>"),
    # Any remaining number, including dotted versions.
    (re.compile(r"(?<![A-Za-z_])\d+(?:\.\d+)*"), "<n>"),
)


def normalize(text: str) -> str:
    """``text`` with paths, ids, numbers, timestamps, UUIDs and hex replaced."""
    out = text.strip()
    # KeyError and friends quote the whole message; that quote is not data.
    if len(out) >= 2 and out[0] == out[-1] and out[0] in "'\"" and out[0] not in out[1:-1]:
        out = out[1:-1]
    for pattern, repl in _VOLATILE:
        out = pattern.sub(repl, out)
    return re.sub(r"\s+", " ", out).strip()


def _frame_module(filename: str) -> str:
    """A frame's file as a dotted module path, independent of where the
    environment lives: ``.../site-packages/sqlalchemy/engine/base.py``
    and ``/src/conda_server/api/channels.py`` become ``sqlalchemy.engine.base``
    and ``conda_server.api.channels``."""
    path = filename.replace("\\", "/")
    for marker in ("/site-packages/", "/dist-packages/", "/src/", "/lib/python"):
        if marker in path:
            path = path.rsplit(marker, 1)[1]
            if marker == "/lib/python":
                # "/lib/python3.12/asyncio/tasks.py" → "asyncio/tasks.py"
                path = path.split("/", 1)[1] if "/" in path else path
            break
    else:
        path = path.rsplit("/", 1)[-1]
    if path.endswith(".py"):
        path = path[:-3]
    return path.strip("/").replace("/", ".")


@dataclass(frozen=True)
class FailureShape:
    """What the fingerprint is computed from."""

    error_type: str
    message: str
    frames: tuple[str, ...]


def shape_of(exc: BaseException) -> FailureShape:
    """The type, message and ``module:function`` stack of ``exc``.

    Follows the ``__cause__`` / ``__context__`` chain to the innermost
    exception's frames as well, because the wrapper raised in our code is
    often generic (``ValueError("cannot parse archive: ...")``) and the
    cause is what tells two failures apart.
    """
    frames: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        for fs in traceback.extract_tb(current.__traceback__):
            frames.append(f"{_frame_module(fs.filename)}:{fs.name}")
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return FailureShape(
        error_type=qualified_type(exc),
        message=str(exc),
        frames=tuple(frames),
    )


def qualified_type(exc: BaseException) -> str:
    cls = type(exc)
    module = cls.__module__
    return (
        cls.__qualname__ if module in ("builtins", "__main__") else f"{module}.{cls.__qualname__}"
    )


def fingerprint(shape: FailureShape, *, where: str = "") -> str:
    """16 hex chars identifying the failure's root cause.

    ``where`` (the route template or job kind) is part of the key: the
    same ``KeyError`` in the upload route and in a reindex are different
    bugs to whoever reads the tracker.
    """
    # Only the frames that are distinct (recursion would otherwise make
    # depth part of the key) and in order.
    frames = tuple(dict.fromkeys(shape.frames))
    text = "\n".join(
        [
            f"v{FINGERPRINT_VERSION}",
            where,
            shape.error_type,
            normalize(shape.message),
            *frames,
        ]
    )
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]
