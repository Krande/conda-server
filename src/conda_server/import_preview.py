"""Runs the solve of an import preview in a process of its own.

The process has a memory limit, a time limit and an environment without the
server's secrets, and only one runs at a time. Its memory is free again when it
ends. The server gives it a directory for its files, removes that afterwards,
and checks the answer. The other side is ``conda_server.import_preview_process``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import signal
import sys
import tempfile
from collections.abc import AsyncIterator, Coroutine, Sequence
from contextlib import asynccontextmanager, suppress
from functools import cache
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from conda_server.config import get_settings
from conda_server.import_preview_process import data_bytes
from conda_server.logging import get_logger
from conda_server.upstream_client import UpstreamNotAllowed
from conda_server.upstream_limits import UpstreamAnswerRefused, UpstreamTooLarge

log = get_logger(__name__)

# Largest preview measured: 95 packages of conda-forge, some for three
# platforms, from whole repodata.json files (December 2026). It needs 0.83 GB
# and, on one processor, 25 seconds. One package needs 0.1 to 0.4 GB.
MEMORY_BYTES = 1024 * 1024 * 1024
PROCESS_SECONDS = 120.0
# The answer for those 95 packages, 1,183 records, is 0.35 MB.
ANSWER_BYTES = 8 * 1024 * 1024

# How long a preview waits for the one that runs, and how many may wait.
WAIT_SECONDS = 30.0
MAX_WAITING = 4

# How much of the process's stderr is kept for the server's log.
_LOG_BYTES = 64 * 1024
_READ_BYTES = 64 * 1024

_COMMAND = (sys.executable, "-P", "-m", "conda_server.import_preview_process")

# All that the process gets of the server's environment: what Python needs to
# start, the certificates to trust and the proxies to use.
_PASSED_ON = (
    "PATH",
    "PYTHONPATH",
    "LD_LIBRARY_PATH",
    "SYSTEMROOT",
    "LANG",
    "LC_ALL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    *(
        name
        for proxy in ("http_proxy", "https_proxy", "all_proxy", "no_proxy")
        for name in (proxy, proxy.upper())
    ),
)
# Thread stacks and the allocator's arenas count as memory used. Without these
# there are more of both the more processors the machine has.
_FEW_THREADS = {"TOKIO_WORKER_THREADS": "4", "RAYON_NUM_THREADS": "4", "MALLOC_ARENA_MAX": "2"}

# Lines the process prints when an allocation fails. It may abort then, or hang.
# Matched at a line's start only: log lines are JSON, and those and others may
# hold any text of the request or the upstream further on.
_ALLOCATION_FAILED = re.compile(
    rb"memory allocation of \d+ bytes failed"
    rb"|MemoryError(?::|\s*$)"
    rb"|OSError: \[Errno 12\]"
    rb"|terminate called after throwing an instance of 'std::bad_alloc'"
)
_THREAD_FAILED = re.compile(rb"OS can't spawn worker thread|RuntimeError: can't start new thread")
# How much of a line's start is looked at. Longer than any of these.
_LINE_START_BYTES = 200
# Seconds between two looks at the process's memory, of about 0.05 ms each.
_MEMORY_LOOK_SECONDS = 0.01
_EXCEPTION_LINE = re.compile(r"([A-Za-z_][\w.]{0,99})(?::|$)")


class PreviewItem(BaseModel):
    name: str
    version: str
    build: str
    subdir: str
    filename: str
    size: int | None
    depends: list[str]


class PreviewUnsolvable(ValueError):
    """The upstream has no solution. The message is the solver's."""


class PreviewUnavailable(Exception):
    """The preview didn't run to its end: others are before it, or the server stops."""


class PreviewProcessFailed(RuntimeError):
    """The process ended without an answer, for no reason that lies with the upstream."""


class _Answer(BaseModel):
    outcome: Literal["solved", "unsolvable", "not_allowed", "refused", "out_of_memory"]
    detail: str = ""
    records: list[PreviewItem] = []


_slot = asyncio.Lock()
_waiting = 0
_running: set[asyncio.Task[list[PreviewItem]]] = set()


async def solve_in_process(
    url: str, solves: Sequence[tuple[str, str]], abandoned: Coroutine[Any, Any, None]
) -> list[PreviewItem]:
    """The records that all ``solves``, pairs of a spec and a subdir, need together.

    Ends the process, and waits for its end, when the caller is cancelled or
    ``abandoned`` returns.

    Raises ``UpstreamNotAllowed`` for a refused address, ``UpstreamAnswerRefused``
    when an answer or the preview is over a limit, or one of the exceptions above.
    """
    task = asyncio.create_task(_solve(url, solves))
    _running.add(task)
    task.add_done_callback(_running.discard)
    watcher = asyncio.create_task(abandoned)
    try:
        await asyncio.wait({task, watcher}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        watcher.cancel()
        _cancel(task)
        await asyncio.wait({task, watcher})
    if task.cancelled():
        raise PreviewUnavailable("the import preview was stopped")
    return task.result()


async def shutdown() -> None:
    """End the previews that still run or wait.

    That is after uvicorn has waited for the requests in progress, previews
    included: without a limit, unless it is started with one.
    """
    tasks = list(_running)
    for task in tasks:
        _cancel(task)
    if tasks:
        await asyncio.wait(tasks)


def _cancel(task: asyncio.Task[Any]) -> None:
    # Once only: a second time would break off the first one's cleaning up.
    if not task.cancelling():
        task.cancel()


@asynccontextmanager
async def _one_at_a_time() -> AsyncIterator[None]:
    global _waiting
    if _waiting >= MAX_WAITING:
        raise PreviewUnavailable("too many import previews are waiting; try again later")
    _waiting += 1
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            await _slot.acquire()
    except TimeoutError:
        raise PreviewUnavailable(
            "another import preview is still running; try again later"
        ) from None
    finally:
        _waiting -= 1
    try:
        yield
    finally:
        _slot.release()


async def _solve(url: str, solves: Sequence[tuple[str, str]]) -> list[PreviewItem]:
    async with _one_at_a_time():
        with tempfile.TemporaryDirectory(prefix="conda-preview-") as directory:
            answer = await _run(url, solves, directory)
    match answer.outcome:
        case "solved":
            return answer.records
        case "unsolvable":
            raise PreviewUnsolvable(answer.detail)
        case "not_allowed":
            raise UpstreamNotAllowed(answer.detail)
        case "refused":
            raise UpstreamAnswerRefused(answer.detail)
        case "out_of_memory":
            log.warning("import.preview_out_of_memory", upstream=url, limit=MEMORY_BYTES)
            raise UpstreamAnswerRefused(
                "this upstream's package data needs more memory than an import preview may use"
            )


async def _run(url: str, solves: Sequence[tuple[str, str]], directory: str) -> _Answer:
    request = {
        "url": url,
        "solves": solves,
        "allowed_internal": get_settings().upstream.allowed_internal,
        "memory_bytes": _memory_limit(),
    }
    try:
        process = await asyncio.create_subprocess_exec(
            *_COMMAND,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_environment(directory),
            # Ctrl-C in a terminal is for the server, which then ends this one.
            start_new_session=True,
        )
    except (OSError, NotImplementedError) as exc:
        raise PreviewProcessFailed("the import preview's process didn't start") from exc

    assert process.stdin is not None
    # stdin stays open: the process ends itself when the server is gone.
    process.stdin.write(json.dumps(request).encode() + b"\n")
    output = _Output(process)
    parts = [
        asyncio.create_task(part)
        for part in (output.read_answer(), output.read_log(), process.wait())
    ]
    watcher = asyncio.create_task(output.watch_memory())
    try:
        _, unfinished = await asyncio.wait(parts, timeout=PROCESS_SECONDS)
    finally:
        _kill(process)
        watcher.cancel()
        # Reads what is left as well: a full pipe would keep the wait from ending.
        await asyncio.wait([*parts, watcher])
        process.stdin.close()
        text = output.pass_on_log()

    if output.out_of_memory:
        return _Answer(outcome="out_of_memory")
    if output.too_large:
        raise UpstreamTooLarge("package records for one preview", ANSWER_BYTES, "bytes")
    if unfinished:
        raise UpstreamAnswerRefused(
            f"the import preview took longer than the limit of {PROCESS_SECONDS:g} seconds"
        )
    if process.returncode == 0:
        with suppress(ValidationError):
            return _Answer.model_validate_json(bytes(output.answer))
    if text:
        log.error("import.preview_output", text=text)
    raise PreviewProcessFailed(_describe_end(process.returncode, text))


class _Output:
    """What a process writes, up to the limits. Ends it when it goes past them."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        self.answer = bytearray()
        self.too_large = False
        self._allocation_failed = False
        self._thread_failed = False
        self._most_memory = 0
        self._log = bytearray()

    async def read_answer(self) -> None:
        assert self._process.stdout is not None
        while part := await self._process.stdout.read(_READ_BYTES):
            if len(self.answer) + len(part) > ANSWER_BYTES:
                self.too_large = True
                _kill(self._process)
            else:
                self.answer += part

    async def read_log(self) -> None:
        assert self._process.stderr is not None
        start = b""  # of the line that isn't complete yet
        while part := await self._process.stderr.read(_READ_BYTES):
            self._log += part[: _LOG_BYTES - len(self._log)]
            first, *others = part.split(b"\n")
            # The last one is looked at before its end: the process may hang there.
            for line in (start + first[:_LINE_START_BYTES], *others):
                start = line[:_LINE_START_BYTES]
                self._look_at_line(start)

    def _look_at_line(self, start: bytes) -> None:
        if _ALLOCATION_FAILED.match(start):
            self._allocation_failed = True
        elif _THREAD_FAILED.match(start):
            self._thread_failed = True
            self._look_at_memory()
        else:
            return
        _kill(self._process)

    async def watch_memory(self) -> None:
        """Remember the most memory the process had: once it ended, nobody can tell."""
        while self._process.returncode is None:
            self._look_at_memory()
            await asyncio.sleep(_MEMORY_LOOK_SECONDS)

    def _look_at_memory(self) -> None:
        # Its number may belong to another process once it was waited for.
        if self._process.returncode is None:
            self._most_memory = max(self._most_memory, data_bytes(self._process.pid))

    @property
    def out_of_memory(self) -> bool:
        # A thread also fails to start at a limit on the number of processes. Its
        # stack is small, so for want of memory it fails near the limit only.
        return self._allocation_failed or (
            self._thread_failed and self._most_memory > MEMORY_BYTES // 2
        )

    def pass_on_log(self) -> str:
        """Write the process's log lines to the server's log. Returns the other output."""
        others = []
        for line in self._log.decode(errors="replace").splitlines():
            try:
                fields = json.loads(line)
                event, name = str(fields["event"]), str(fields["logger"])
            except (ValueError, TypeError, KeyError):
                others.append(line)
                continue
            known = {key: str(fields[key]) for key in ("host", "exception") if key in fields}
            get_logger(name).warning(event, **known)
        return "\n".join(others).strip()


def _kill(process: asyncio.subprocess.Process) -> None:
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.kill()


def _describe_end(returncode: int | None, text: str) -> str:
    end = f"status {returncode}"
    if returncode is not None and returncode < 0:
        with suppress(ValueError):
            end = signal.Signals(-returncode).name
    # Only the exception's type: its message may hold what the upstream sent.
    error = _EXCEPTION_LINE.match(text.rsplit("\n", 1)[-1])
    return f"the import preview's process ended with {end}" + (
        f" after {error[1]}" if error else ""
    )


def _environment(directory: str) -> dict[str, str]:
    passed_on = {name: os.environ[name] for name in _PASSED_ON if name in os.environ}
    return passed_on | _FEW_THREADS | dict.fromkeys(("TMPDIR", "TEMP", "TMP"), directory)


def _memory_limit() -> int | None:
    if sys.platform == "linux":
        return MEMORY_BYTES
    _warn_without_limit()
    return None


@cache
def _warn_without_limit() -> None:
    log.warning("import.preview_without_memory_limit", platform=sys.platform)
