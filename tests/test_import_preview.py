"""The process that an import preview's solve runs in."""

from __future__ import annotations

import asyncio
import gc
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import suppress
from pathlib import Path

import pytest
import pytest_asyncio

from conda_server import import_preview, import_preview_process
from conda_server.api import channel_imports
from conda_server.config import Settings, reset_settings, set_settings
from tests.conftest import make_session_cookie
from tests.test_upstream import _seed_channel, _seed_user, _serve_records

MIB = 1024 * 1024
linux_only = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")

OUT_OF_MEMORY = "needs more memory than an import preview may use"
FAILED = "the import preview failed in the server"

# Parts of scripts that stand in for the process.
ANSWER = """
import json, os, signal, sys, time
request = json.loads(sys.stdin.readline())
record = dict(name="demo", version="1.0", build="0", subdir="linux-64",
              filename="demo-1.0-0.conda", size=1, depends=[])
answer = json.dumps(dict(outcome="solved", records=[record]))
def end(number):
    sys.stdout.flush()
    sys.stderr.flush()
    os.kill(os.getpid(), number)
"""
SLEEP = ANSWER + "time.sleep(60)"


@pytest.fixture
def temp(monkeypatch, tmp_path) -> Path:
    path = tmp_path / "temp"
    path.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(path))
    return path


@pytest.fixture
def started(monkeypatch) -> list[asyncio.subprocess.Process]:
    """The processes that previews have started."""
    processes = []
    create = asyncio.create_subprocess_exec

    async def _create(*args, **kwargs):
        processes.append(await create(*args, **kwargs))
        return processes[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _create)
    return processes


@pytest.fixture
def reported(monkeypatch) -> list[Exception]:
    seen: list[Exception] = []
    monkeypatch.setattr(channel_imports, "report_exception", lambda exc, **_: seen.append(exc))
    monkeypatch.setattr(
        "conda_server.issue_report.middleware.report_exception", lambda exc, **_: seen.append(exc)
    )
    return seen


@pytest.fixture
def script(monkeypatch):
    def _script(text: str) -> None:
        monkeypatch.setattr(import_preview, "_COMMAND", (sys.executable, "-c", text))

    return _script


@pytest_asyncio.fixture
async def preview(app, client, local_server, allow, temp, started, monkeypatch):
    """Asks for a preview of a small channel. Nothing may be left of it."""
    monkeypatch.setattr(import_preview, "_slot", asyncio.Lock())
    allow("127.0.0.1")
    await _seed_channel("target", owner=await _seed_user())
    client.cookies.set("session", make_session_cookie("u-user"))
    _serve_records(local_server, [("demo", "1.0", "0", 10, ["dep"]), ("dep", "2.0", "0", 20, [])])

    async def _preview():
        return await client.post(
            "/api/channels/target/import/preview",
            json={
                "upstream_url": f"http://127.0.0.1:{local_server.port}",
                "packages": [{"subdir": "linux-64", "filename": "demo-1.0-0.conda"}],
            },
        )

    yield _preview
    assert [p.returncode for p in started if p.returncode is None] == []
    assert list(temp.iterdir()) == []
    assert (import_preview._waiting, import_preview._slot.locked()) == (0, False)


def _logged(caplog) -> list[dict]:
    return [record.msg for record in caplog.records if isinstance(record.msg, dict)]


async def _until(condition) -> None:
    async with asyncio.timeout(20):
        while not condition():
            await asyncio.sleep(0.01)


def _has_ended(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except (FileNotFoundError, ProcessLookupError):
        # The second one if it goes between the opening and the reading.
        return True
    # Without an init process that collects it, it stays as a zombie.
    return ") Z " in stat


# --- the result ------------------------------------------------------------


async def test_result(preview, started, reported):
    resp = await preview()
    assert resp.status_code == 200, resp.text
    demo = {"name": "demo", "version": "1.0", "build": "0", "subdir": "linux-64"}
    dep = demo | {"name": "dep", "version": "2.0"}
    assert resp.json()["direct_requested"] == [
        demo | {"filename": "demo-1.0-0.conda", "size": 10, "depends": ["dep"]}
    ]
    assert resp.json()["transitive_new"] == [
        dep | {"filename": "dep-2.0-0.conda", "size": 20, "depends": []}
    ]
    assert [p.returncode for p in started] == [0]
    assert reported == []


def test_process_imports_neither_api_nor_database():
    code = (
        "import sys, conda_server.import_preview_process, conda_server.upstream_repodata\n"
        "names = ('conda_server.api', 'conda_server.db', 'conda_server.models',"
        " 'fastapi', 'sqlalchemy')\n"
        "sys.exit(', '.join(n for n in names if n in sys.modules) or 0)"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (0, "")


# --- memory ----------------------------------------------------------------


@linux_only
@pytest.mark.parametrize("limit", [40, 44, 48])
async def test_over_the_memory_limit(preview, client, monkeypatch, reported, limit):
    monkeypatch.setattr(import_preview, "MEMORY_BYTES", limit * MIB)
    asked = asyncio.create_task(preview())
    during = 0
    while not asked.done():
        assert (await client.get("/api/channels/target")).status_code == 200
        during += 1
        await asyncio.sleep(0.01)
    resp = asked.result()
    assert during > 1
    assert (await client.get("/api/channels/target")).status_code == 200
    assert resp.status_code == 502, resp.text
    assert OUT_OF_MEMORY in resp.json()["detail"]
    assert reported == []


@linux_only
async def test_process_has_the_limits(preview, monkeypatch, tmp_path):
    seen = tmp_path / "limits"
    code = (
        "import resource\n"
        "from conda_server import import_preview_process as process\n"
        "def answer(request):\n"
        "    limits = [resource.getrlimit(k) for k in (resource.RLIMIT_DATA, resource.RLIMIT_CORE)]\n"
        f"    open({str(seen)!r}, 'w').write(repr(limits))\n"
        "    return {'outcome': 'solved', 'records': []}\n"
        "process._answer = answer\n"
        "process.main()\n"
    )
    monkeypatch.setattr(import_preview, "_COMMAND", (sys.executable, "-c", code))
    assert (await preview()).status_code == 200
    limit = import_preview.MEMORY_BYTES
    assert seen.read_text() == repr([(limit, limit), (0, 0)])


async def test_system_without_a_memory_limit(preview, monkeypatch, caplog):
    monkeypatch.setattr(import_preview.sys, "platform", "other")
    monkeypatch.setattr(import_preview, "MEMORY_BYTES", MIB)
    import_preview._warn_without_limit.cache_clear()
    for _ in range(2):
        assert (await preview()).status_code == 200
    assert [x["event"] for x in _logged(caplog)].count("import.preview_without_memory_limit") == 1


@linux_only
async def test_server_does_not_keep_what_a_preview_used(preview, script):
    script(ANSWER + "used = bytearray(300 << 20)\nprint(answer)")

    def resident() -> int:
        gc.collect()
        return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")

    assert (await preview()).status_code == 200
    before = resident()
    for _ in range(3):
        assert (await preview()).status_code == 200
    assert resident() - before < 20 * MIB


# --- how the process can end -----------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "print('memory allocation of 4096 bytes failed', file=sys.stderr); end(signal.SIGABRT)",
        "print('memory allocation of 4096 bytes failed', file=sys.stderr, flush=True); time.sleep(60)",
        "raise MemoryError",
        "print('MemoryError', file=sys.stderr, flush=True); print(answer)",
        "print(json.dumps({'outcome': 'out_of_memory'}))",
    ],
    ids=["abort", "hang", "exception", "with an answer", "said so"],
)
async def test_allocation_that_fails(preview, script, reported, text):
    script(ANSWER + text)
    resp = await preview()
    assert resp.status_code == 502, resp.text
    assert OUT_OF_MEMORY in resp.json()["detail"]
    assert reported == []


@pytest.mark.parametrize("rest", ["ation of 4096 bytes failed", "ation of 4096 bytes failed\\n"])
async def test_message_that_arrives_in_two_parts(preview, script, monkeypatch, rest):
    """The process is ended at once, not at its time limit."""
    monkeypatch.setattr(import_preview, "PROCESS_SECONDS", 10.0)
    script(
        ANSWER
        + "os.write(2, b'a line\\nmemory alloc')\ntime.sleep(0.2)\n"
        + f"os.write(2, b'{rest}')\ntime.sleep(60)"
    )
    resp = await preview()
    assert resp.status_code == 502, resp.text
    assert OUT_OF_MEMORY in resp.json()["detail"]


@pytest.mark.parametrize(
    "line",
    [
        json.dumps({"event": "x", "logger": "x", "host": "bad_alloc.internal"}),
        json.dumps({"event": "x", "logger": "x", "exception": "Traceback:\nMemoryError"}),
        json.dumps({"event": "memory allocation of 4096 bytes failed", "logger": "x"}),
        "no package 'memory allocation of 4096 bytes failed'",
        "ValueError: MemoryError",
        "MemoryErrors are described elsewhere",
        "x" * 100_000 + "MemoryError",
    ],
    ids=["host", "exception", "event", "quoted", "message", "word", "long line"],
)
async def test_words_that_are_no_failed_allocation(preview, script, reported, line):
    script(ANSWER + f"print({line!r}, file=sys.stderr, flush=True)\nprint(answer)")
    resp = await preview()
    assert resp.status_code == 200, resp.text
    assert reported == []


async def test_refused_host_named_like_a_failed_allocation(
    preview, client, monkeypatch, caplog, reported
):
    # Refused by its name, so that no test asks a name server.
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    resp = await client.post(
        "/api/channels/target/import/preview",
        json={
            "upstream_url": "http://bad_alloc.internal",
            "packages": [{"subdir": "linux-64", "filename": "demo-1.0-0.conda"}],
        },
    )
    assert resp.status_code == 400, resp.text
    assert "'bad_alloc.internal' is not allowed" in resp.json()["detail"]
    assert "bad_alloc.internal" in [x.get("host") for x in _logged(caplog)]
    assert reported == []


async def test_failed_allocation_that_is_only_logged(preview, monkeypatch, reported):
    """As asyncio does with an exception in a callback. The solve then never ends."""
    monkeypatch.setattr(import_preview, "PROCESS_SECONDS", 10.0)
    code = (
        "import asyncio\n"
        "from conda_server import import_preview_process as process\n"
        "async def solve(request):\n"
        "    context = {'message': 'failed', 'exception': MemoryError()}\n"
        "    asyncio.get_running_loop().call_exception_handler(context)\n"
        "    await asyncio.sleep(60)\n"
        "process.solve = solve\n"
        "process.main()\n"
    )
    monkeypatch.setattr(import_preview, "_COMMAND", (sys.executable, "-c", code))
    resp = await preview()
    assert resp.status_code == 502, resp.text
    assert OUT_OF_MEMORY in resp.json()["detail"]
    assert reported == []


@linux_only
@pytest.mark.parametrize(("used", "status"), [(60, 502), (0, 500)])
@pytest.mark.parametrize(
    "message", ["OS can't spawn worker thread: Resource", "RuntimeError: can't start new thread"]
)
@pytest.mark.parametrize(
    ("ending", "times"),
    [("time.sleep(60)", 1), ("os._exit(1)", 10), ("end(signal.SIGABRT)", 10)],
    ids=["hang", "exit", "abort"],
)
async def test_thread_that_does_not_start(
    preview, script, reported, monkeypatch, message, used, status, ending, times
):
    """For want of memory only if the process was near its limit.

    Repeated, as the process may be gone before its message is read.
    """
    monkeypatch.setattr(import_preview, "MEMORY_BYTES", 100 * MIB)
    script(
        ANSWER
        + f"used = bytearray({used} << 20)\n"
        + f"print({message!r}, file=sys.stderr, flush=True)\n{ending}"
    )
    answers = [await preview() for _ in range(times)]
    assert [resp.status_code for resp in answers] == [status] * times
    detail = OUT_OF_MEMORY if status == 502 else FAILED
    assert all(detail in resp.json()["detail"] for resp in answers)
    assert len(reported) == (0 if status == 502 else times)


@pytest.mark.parametrize(
    ("text", "end"),
    [
        ("print(answer); end(signal.SIGKILL)", "SIGKILL"),
        ("print(answer); end(signal.SIGABRT)", "SIGABRT"),
        ("print(answer); sys.stdout.flush(); os._exit(3)", "status 3"),
        ("raise ValueError('private')", "status 1 after ValueError"),
        ("print(answer[:-9])", "status 0"),
        ("print(answer.replace('demo-1.0-0.conda\"', '\\\\ud800\"'))", "status 0"),
        ('print(\'{"outcome": "solved", "records": [{}]}\')', "status 0"),
        ("", "status 0"),
    ],
    ids=["killed", "aborted", "status", "exception", "cut off", "text", "fields", "nothing"],
)
async def test_unexplained_end(preview, script, reported, caplog, text, end):
    script(ANSWER + text)
    resp = await preview()
    assert resp.status_code == 500
    assert FAILED in resp.json()["detail"]
    assert [str(exc) for exc in reported] == [f"the import preview's process ended with {end}"]
    logged = _logged(caplog)
    assert [x["event"] for x in logged].count("import.preview_failed") == 1
    assert ("ValueError: private" in str(logged)) == ("private" in text)


async def test_process_that_does_not_start(preview, monkeypatch, reported):
    monkeypatch.setattr(import_preview, "_COMMAND", ("/nonexistent/python",))
    resp = await preview()
    assert (resp.status_code, len(reported)) == (500, 1)
    assert FAILED in resp.json()["detail"]


async def test_answer_over_its_limit(preview, script, monkeypatch, reported):
    monkeypatch.setattr(import_preview, "ANSWER_BYTES", 1000)
    script(ANSWER + "print(' ' * 5_000_000 + answer)\ntime.sleep(60)")
    resp = await preview()
    assert resp.status_code == 502
    assert "over the limit of 1000 bytes" in resp.json()["detail"]
    assert reported == []


async def test_much_output_on_stderr(preview, script, caplog):
    script(ANSWER + "print('x' * 5_000_000, file=sys.stderr)\nprint(answer)")
    assert (await preview()).status_code == 200
    script(ANSWER + "print('x' * 5_000_000, file=sys.stderr)\nend(signal.SIGKILL)")
    assert (await preview()).status_code == 500
    assert len(str(_logged(caplog))) < 70_000


async def test_time_limit(preview, script, monkeypatch, reported):
    monkeypatch.setattr(import_preview, "PROCESS_SECONDS", 0.5)
    script(SLEEP)
    resp = await preview()
    assert resp.status_code == 502
    assert "took longer than the limit of 0.5 seconds" in resp.json()["detail"]
    assert reported == []


async def test_time_limit_covers_a_slow_upstream(preview, local_server, monkeypatch, reported):
    """The whole of a repodata.json, not only the wait for its next bytes."""
    monkeypatch.setattr(import_preview, "PROCESS_SECONDS", 2.0)
    local_server.pause = 0.1
    resp = await preview()
    assert resp.status_code == 502
    assert "took longer than the limit of 2 seconds" in resp.json()["detail"]
    assert reported == []


# --- requests and servers that end -----------------------------------------


async def test_cancelled_request(preview, script, started, temp):
    script(SLEEP)
    asked = asyncio.create_task(preview())
    await _until(lambda: started)
    assert len(list(temp.iterdir())) == 1
    asked.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asked
    await _until(lambda: not import_preview._running)
    assert started[0].returncode is not None


async def test_client_that_disconnects(preview, script, started, app, local_server):
    script(SLEEP)
    body = json.dumps(
        {
            "upstream_url": f"http://127.0.0.1:{local_server.port}",
            "packages": [{"subdir": "linux-64", "filename": "demo-1.0-0.conda"}],
        }
    ).encode()
    path = "/api/channels/target/import/preview"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"content-type", b"application/json"),
            (b"cookie", f"session={make_session_cookie('u-user')}".encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if messages:
            return messages.pop()
        await _until(lambda: started)
        return {"type": "http.disconnect"}

    async def send(message) -> None:
        pass

    async with asyncio.timeout(20):
        await app(scope, receive, send)
    assert started[0].returncode == -signal.SIGKILL


async def test_shutdown_ends_previews(preview, script, started, reported):
    script(SLEEP)
    asked = [asyncio.create_task(preview()) for _ in range(2)]
    await _until(lambda: started and import_preview._waiting)
    await import_preview.shutdown()
    assert [p.returncode for p in started] == [-signal.SIGKILL]
    assert [(await a).status_code for a in asked] == [503, 503]
    assert reported == []


@linux_only
async def test_process_ends_with_a_killed_server(tmp_path):
    """Nobody else would end it then."""
    server = (
        "import json, subprocess, sys, time\n"
        "code = 'import time\\n'"
        "    'from conda_server import import_preview_process as p\\n'"
        "    'p._answer = lambda _: time.sleep(60)\\n'"
        "    'p.main()'\n"
        "child = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE,"
        " stdout=subprocess.DEVNULL)\n"
        "child.stdin.write(json.dumps({'memory_bytes': None}).encode() + b'\\n')\n"
        "child.stdin.flush()\n"
        "print(child.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", server, stdout=asyncio.subprocess.PIPE
    )
    pid = int(await process.stdout.readline())

    try:
        await asyncio.sleep(0.5)
        assert not _has_ended(pid)
        process.kill()
        await process.wait()
        await _until(lambda: _has_ended(pid))
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        if not _has_ended(pid):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


# --- one at a time ---------------------------------------------------------


async def test_second_preview_waits(preview, script, started):
    script(ANSWER + "time.sleep(0.3)\nprint(answer)")
    begun = time.monotonic()
    first, second = await asyncio.gather(preview(), preview())
    assert (first.status_code, second.status_code) == (200, 200)
    assert len(started) == 2
    assert time.monotonic() - begun >= 0.6


async def test_wait_is_limited(preview, script, monkeypatch, started):
    monkeypatch.setattr(import_preview, "WAIT_SECONDS", 0.2)
    script(ANSWER + "time.sleep(1.5)\nprint(answer)")
    first = asyncio.create_task(preview())
    await _until(lambda: started)
    second = await preview()
    assert second.status_code == 503
    assert "another import preview is still running" in second.json()["detail"]
    assert (await first).status_code == 200


async def test_few_may_wait(preview, script, monkeypatch, started):
    monkeypatch.setattr(import_preview, "MAX_WAITING", 1)
    script(ANSWER + "time.sleep(0.5)\nprint(answer)")
    first = asyncio.create_task(preview())
    await _until(lambda: started)
    second = asyncio.create_task(preview())
    await _until(lambda: import_preview._waiting)
    third = await preview()
    assert third.status_code == 503
    assert "too many import previews are waiting" in third.json()["detail"]
    assert [(await first).status_code, (await second).status_code] == [200, 200]


# --- what the process is given ---------------------------------------------


async def test_process_gets_no_secret(preview, monkeypatch, tmp_path):
    secrets = {
        "CONDA_SERVER_DATABASE__URL": "sqlite+aiosqlite:///marked",
        "CONDA_SERVER_AUTH__SESSION_SECRET": "marked-session-secret-of-the-server",
        "CONDA_SERVER_AUTH__OIDC__CLIENT_SECRET": "marked",
        "CONDA_SERVER_STORAGE__SECRET_ACCESS_KEY": "marked",
        "CONDA_SERVER_UPSTREAM__ALLOWED_INTERNAL": '["127.0.0.1"]',
        "AWS_SECRET_ACCESS_KEY": "marked",
        "ISSUE_REPORT_TOKEN": "marked",
        "HOME": "/marked",
    }
    for name, value in secrets.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    (tmp_path / "conda-server.toml").write_text('[database]\nurl = "marked"\n')
    monkeypatch.chdir(tmp_path)
    cookie_settings = Settings()
    # The app was made with the settings of the other tests: keep its secret.
    cookie_settings.auth.session_secret = "test-secret-not-for-production-use"
    set_settings(cookie_settings)

    seen = tmp_path / "seen"
    code = (
        "import os\n"
        "from conda_server import config, import_preview_process as process\n"
        "solve = process.solve\n"
        "async def spy(request):\n"
        "    held = repr((dict(os.environ), request, config.get_settings().model_dump()))\n"
        f"    open({str(seen)!r}, 'w').write(held)\n"
        "    return await solve(request)\n"
        "process.solve = spy\n"
        "process.main()\n"
    )
    monkeypatch.setattr(import_preview, "_COMMAND", (sys.executable, "-P", "-c", code))
    try:
        resp = await preview()
    finally:
        reset_settings()
    assert resp.status_code == 200, resp.text
    held = seen.read_text()
    assert "'NO_PROXY': '127.0.0.1'" in held
    assert "marked" not in held
    assert "session-secret" not in held


async def test_refusal_is_logged_by_the_server(preview, allow, local_server, caplog, reported):
    allow()
    resp = await preview()
    assert resp.status_code == 400
    assert "upstream.allowed_internal" in resp.json()["detail"]
    refused = [x for x in _logged(caplog) if x["event"] == "upstream.refused"]
    assert {(x["host"], x["logger"], x["level"]) for x in refused} == {
        ("127.0.0.1", "conda_server.upstream_client", "warning")
    }
    assert (local_server.requests, reported) == ([], [])


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (MemoryError(), True),
        (OSError(12, "Cannot allocate memory"), True),
        (RuntimeError("can't start new thread"), False),
        (SystemError("error return without exception set"), False),
        (OSError(28, "No space left on device"), False),
        (ValueError("MemoryError"), False),
    ],
)
def test_errors_that_mean_too_little_memory(error, expected):
    limit = 1 << 50  # far away
    assert import_preview_process._is_out_of_memory(error, limit) is expected
    try:
        raise RuntimeError("wrapped") from error
    except RuntimeError as wrapped:
        assert import_preview_process._is_out_of_memory(wrapped, limit) is expected
