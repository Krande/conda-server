"""The process of an import preview: fetches the upstream's repodata and solves.

``conda_server.import_preview`` starts it as ``python -m`` with a request on
stdin, and reads an answer from stdout. Both are one line of JSON. Log lines go
to stderr, as JSON too.

It must start fast and hold no secret, so it imports neither the API nor the
database modules, and takes the settings it needs from the request instead of
loading them. The memory limit is set before anything large is imported.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import sys
import threading
import traceback
from collections.abc import Iterator
from contextlib import suppress
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import rattler

# Seconds for one solve, its downloads included.
_SOLVE_SECONDS = 60
# Threads that parse files, and the stack of each. Python's own numbers follow
# the machine's processors, and stacks count as memory used.
_THREADS = 4
_STACK_BYTES = 1024 * 1024

# Permissive virtual-package shims keyed by target subdir. The pod can't
# detect virtuals for the requesting client's machine, but every modern
# conda-forge build pins __glibc / __osx / __win at a floor we can
# satisfy with a high enough version. False positives are acceptable
# here — the operator decides whether to import, then conda/pixi
# re-solves on the install side with real virtuals.
_VIRTUAL_PACKAGE_FAKES: dict[str, list[tuple[str, str, str]]] = {
    "linux-64": [
        ("__archspec", "1", "x86_64"),
        ("__linux", "6.0", "0"),
        ("__unix", "0", "0"),
        ("__glibc", "2.99", "0"),
    ],
    "linux-aarch64": [
        ("__archspec", "1", "aarch64"),
        ("__linux", "6.0", "0"),
        ("__unix", "0", "0"),
        ("__glibc", "2.99", "0"),
    ],
    "linux-ppc64le": [
        ("__archspec", "1", "ppc64le"),
        ("__linux", "6.0", "0"),
        ("__unix", "0", "0"),
        ("__glibc", "2.99", "0"),
    ],
    "osx-64": [
        ("__archspec", "1", "x86_64"),
        ("__osx", "14.0", "0"),
        ("__unix", "0", "0"),
    ],
    "osx-arm64": [
        ("__archspec", "1", "arm64"),
        ("__osx", "14.0", "0"),
        ("__unix", "0", "0"),
    ],
    "win-64": [
        ("__archspec", "1", "x86_64"),
        ("__win", "0", "0"),
    ],
}


def _limit_resources(memory_bytes: int | None) -> None:
    if memory_bytes is None:
        return
    import resource

    def lower(kind: int, value: int) -> None:
        hard = resource.getrlimit(kind)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(kind, (value, value))

    lower(resource.RLIMIT_DATA, memory_bytes)
    # Running into the limit may abort the process, which must leave no file.
    lower(resource.RLIMIT_CORE, 0)


def _end_with_the_server() -> None:
    """End this process once stdin closes: the server holds the other end."""

    def wait() -> None:
        with suppress(OSError):
            while os.read(0, 4096):
                pass
        os._exit(1)

    threading.Thread(target=wait, daemon=True).start()


def data_bytes(pid: int) -> int:
    """What a process has that counts against its memory limit, 0 if unknown."""
    with suppress(OSError, ValueError, IndexError), open(f"/proc/{pid}/status") as status:
        for line in status:
            if line.startswith("VmData:"):
                return int(line.split()[1]) * 1024
    return 0


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _is_out_of_memory(exc: BaseException, memory_bytes: int | None) -> bool:
    """Whether ``exc`` comes from an allocation that failed."""
    for cause in _causes(exc):
        if isinstance(cause, MemoryError):
            return True
        if isinstance(cause, OSError) and cause.errno == errno.ENOMEM:
            return True
        if type(cause).__name__ == "ZstdError" and "llocat" in str(cause):
            return True
        # These have other causes, too: a limit on the number of processes, or
        # a bug. What is asked for is small, so it fails near the limit only.
        ambiguous = isinstance(cause, SystemError) or any(
            text in str(cause) for text in ("can't start new thread", "can't spawn worker thread")
        )
        if ambiguous and memory_bytes is not None and data_bytes(os.getpid()) > memory_bytes // 2:
            return True
    return False


async def solve(request: dict[str, Any]) -> dict[str, Any]:
    """The records of all solves together, or why there are none."""
    import asyncio
    import datetime as dt
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from tempfile import gettempdir

    import rattler

    from conda_server.upstream_client import UpstreamNotAllowed
    from conda_server.upstream_repodata import UpstreamRepodata

    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(_THREADS))

    failure: BaseException | None = None

    class Source(UpstreamRepodata):
        """Keeps what went wrong: rattler turns an exception raised here into text."""

        async def fetch_package_records(
            self, platform: rattler.Platform, name: rattler.PackageName
        ) -> list[rattler.RepoDataRecord]:
            nonlocal failure
            try:
                return await super().fetch_package_records(platform, name)
            except Exception as exc:
                failure = failure or exc
                raise

    # rattler.solve wants a Gateway. The upstream's repodata comes from the
    # source above, which the gateway doesn't cache, so this one stays empty.
    gateway = rattler.Gateway(cache_dir=Path(gettempdir()) / "rattler-cache")

    records: dict[tuple[str, str], dict[str, Any]] = {}
    with Source(request["url"]) as source:
        for spec, target_subdir in request["solves"]:
            try:
                batch = await rattler.solve(
                    sources=[source],
                    specs=[spec],
                    gateway=gateway,
                    platforms=sorted({target_subdir, "noarch"}),
                    virtual_packages=_virtual_packages_for(target_subdir),
                    timeout=dt.timedelta(seconds=_SOLVE_SECONDS),
                )
            except Exception as exc:
                for error in (failure, exc):
                    if error and _is_out_of_memory(error, request["memory_bytes"]):
                        raise MemoryError from exc
                if source.refused is not None:
                    not_allowed = isinstance(source.refused, UpstreamNotAllowed)
                    return {
                        "outcome": "not_allowed" if not_allowed else "refused",
                        "detail": str(source.refused),
                    }
                # rattler raises a SolverError with a structured "no
                # candidates" message — surface it verbatim, prefixed
                # with the failing spec + platform so the UI can
                # pinpoint which pick broke.
                return {
                    "outcome": "unsolvable",
                    "detail": f"solve failed for {spec!r} on {target_subdir}: {exc}",
                }
            for record in batch:
                key = (record.subdir, record.file_name)
                if key not in records:
                    records[key] = {
                        "name": record.name.source or record.name.normalized,
                        "version": str(record.version),
                        "build": str(record.build),
                        "subdir": record.subdir,
                        "filename": record.file_name,
                        "size": record.size,
                        "depends": list(record.depends or []),
                    }
    return {"outcome": "solved", "records": list(records.values())}


def _virtual_packages_for(subdir: str) -> list[rattler.GenericVirtualPackage]:
    import rattler

    return [
        rattler.GenericVirtualPackage(
            rattler.PackageName(name), rattler.Version(version), rattler.BuildString(build)
        )
        for name, version, build in _VIRTUAL_PACKAGE_FAKES.get(subdir, [])
    ]


def _end_when_out_of_memory(record: logging.LogRecord, memory_bytes: int | None) -> bool:
    """A filter for log records. asyncio only logs what fails in a callback, and
    whoever waits for that callback would then wait for good."""
    exc = record.exc_info[1] if record.exc_info else None
    if exc is not None and _is_out_of_memory(exc, memory_bytes):
        # The server knows this line.
        os.write(2, b"\nMemoryError\n")
        os._exit(1)
    return True


def _answer(request: dict[str, Any]) -> dict[str, Any]:
    import asyncio

    from conda_server.config import LoggingSettings, Settings, UpstreamSettings, set_settings
    from conda_server.logging import configure_logging

    configure_logging(LoggingSettings(level="WARNING", format="json"), stream=sys.stderr)
    for handler in logging.getLogger().handlers:
        handler.addFilter(lambda rec: _end_when_out_of_memory(rec, request["memory_bytes"]))
    # model_construct reads neither the environment nor the settings file.
    set_settings(
        Settings.model_construct(
            upstream=UpstreamSettings(allowed_internal=request["allowed_internal"])
        )
    )
    return asyncio.run(solve(request))


def main() -> None:
    request = json.loads(sys.stdin.buffer.readline())
    # Only the answer may go to stdout, whatever a library prints.
    answers = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    _limit_resources(request["memory_bytes"])
    threading.stack_size(_STACK_BYTES)
    try:
        _end_with_the_server()
        answer = _answer(request)
    # BaseException: a panic in rattler is one.
    except BaseException as exc:
        if _is_out_of_memory(exc, request["memory_bytes"]):
            answer = {"outcome": "out_of_memory"}
        else:
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)
    answers.write(json.dumps(answer).encode())
    answers.close()
    # Not by way of the interpreter's end, which waits for threads.
    os._exit(0)


if __name__ == "__main__":
    main()
