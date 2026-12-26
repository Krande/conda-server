"""Every record, whichever library made it, is written once, by one handler."""

from __future__ import annotations

import io
import json
import logging
import sys
import warnings

import pytest
import structlog
import uvicorn
from sqlalchemy import create_engine, text
from typer.testing import CliRunner

from conda_server import cli
from conda_server.config import LoggingSettings, reset_settings
from conda_server.logging import configure_logging, get_logger

LIBRARY_LOGGERS = (
    "uvicorn",
    "uvicorn.error",
    "uvicorn.access",
    "uvicorn.asgi",
    "sqlalchemy.engine.Engine",
    "py.warnings",
)


@pytest.fixture(autouse=True)
def _logging_state():
    """Start from untouched library loggers, and put everything back."""
    root = logging.getLogger()
    loggers = [root, *map(logging.getLogger, LIBRARY_LOGGERS)]
    saved = [(x, x.handlers[:], x.level, x.propagate, x.disabled) for x in loggers]
    config = structlog.get_config()
    for logger in loggers[1:]:
        logger.handlers, logger.propagate, logger.disabled = [], True, False
        logger.setLevel(logging.NOTSET)
    yield
    logging.captureWarnings(False)
    structlog.configure(**config)
    for logger, handlers, level, propagate, disabled in saved:
        logger.handlers, logger.propagate, logger.disabled = handlers, propagate, disabled
        logger.setLevel(level)


@pytest.fixture
def lines(capsys):
    """What was written since the last call, to either stream."""

    def _read() -> list[str]:
        captured = capsys.readouterr()
        return (captured.out + captured.err).splitlines()

    return _read


def _only(lines: list[str]) -> dict:
    assert len(lines) == 1, lines
    record = json.loads(lines[0])
    assert record["timestamp"].endswith("Z")
    return record


def _configure(level: str = "INFO", format: str = "json") -> None:
    configure_logging(LoggingSettings(level=level, format=format))


def test_a_structlog_record(lines):
    _configure()
    get_logger("test.structlog").warning("thing.done", count=2)
    record = _only(lines())
    del record["timestamp"]
    assert record == {
        "event": "thing.done",
        "level": "warning",
        "logger": "test.structlog",
        "count": 2,
    }


def test_a_stdlib_record(lines):
    _configure()
    logging.getLogger("test.stdlib").info("took %d ms", 3)
    record = _only(lines())
    del record["timestamp"]
    assert record == {"event": "took 3 ms", "level": "info", "logger": "test.stdlib"}


@pytest.mark.parametrize("name", ["uvicorn", "uvicorn.error", "uvicorn.access", "uvicorn.asgi"])
@pytest.mark.parametrize("own_handlers", [True, False], ids=["command", "serve"])
def test_a_uvicorn_record(lines, name, own_handlers):
    # What the uvicorn command does before it imports the app; `serve` passes None.
    uvicorn.Config("unused:app", **({} if own_handlers else {"log_config": None}))
    _configure()
    if name == "uvicorn.access":
        args = ("127.0.0.1:5", "GET", "/a?b=c", "1.1", 200)
        logging.getLogger(name).info('%s - "%s %s HTTP/%s" %d', *args)
        event = '127.0.0.1:5 - "GET /a?b=c HTTP/1.1" 200'
    else:
        logging.getLogger(name).info("ready", extra={"color_message": "\x1b[1mready"})
        event = "ready"
    record = _only(lines())
    assert (record["event"], record["level"], record["logger"]) == (event, "info", name)


def test_uvicorns_access_log_stays_off_when_it_is_switched_off(lines):
    uvicorn.Config("unused:app", access_log=False)
    _configure()
    access = logging.getLogger("uvicorn.access")
    assert not access.hasHandlers()  # what uvicorn asks before it logs a request
    logging.getLogger("uvicorn.error").info("ready")
    assert _only(lines())["event"] == "ready"


@pytest.mark.parametrize("kind", [logging.getLogger, get_logger])
def test_a_traceback_stays_inside_its_line(lines, kind):
    _configure()
    try:
        raise ValueError("broken")
    except ValueError:
        kind("test.exception").exception("failed")
    record = _only(lines())
    assert (record["event"], record["level"]) == ("failed", "error")
    assert record["exception"].startswith("Traceback (most recent call last):\n")
    assert record["exception"].endswith("ValueError: broken")


def test_a_warning(lines):
    _configure()
    with warnings.catch_warnings():
        warnings.simplefilter("always")
        # catch_warnings, which pytest uses too, undoes the redirection.
        logging.captureWarnings(False)
        _configure()
        warnings.warn("look out", UserWarning, stacklevel=1)
    record = _only(lines())
    assert (record["logger"], record["level"]) == ("py.warnings", "warning")
    assert "UserWarning: look out" in record["event"]


def test_sqlalchemys_echo_is_written_once(lines):
    _configure()
    engine = create_engine("sqlite://", echo=True)
    with engine.connect() as connection:
        connection.execute(text("SELECT 42"))
    engine.dispose()
    records = [json.loads(line) for line in lines()]
    assert {r["logger"] for r in records} == {"sqlalchemy.engine.Engine"}
    assert [r["event"] for r in records].count("SELECT 42") == 1


def test_configuring_twice_keeps_one_handler_and_uses_the_last_settings(lines):
    log = get_logger("test.twice")
    _configure(level="ERROR", format="console")
    count = len(logging.getLogger().handlers)
    log.error("first")
    assert len(lines()) == 1
    _configure()
    assert len(logging.getLogger().handlers) == count
    log.info("second")
    assert _only(lines())["event"] == "second"
    logging.getLogger("test.twice").info("third")
    assert _only(lines())["event"] == "third"


def test_the_level_applies_to_every_kind(lines):
    uvicorn.Config("unused:app")  # sets its loggers to INFO
    _configure(level="WARNING")
    names = ("test.level", "uvicorn.error", "uvicorn.access")
    for log in (get_logger("test.level"), *map(logging.getLogger, names)):
        log.info("hidden")
        log.warning("shown")
    assert [json.loads(line)["event"] for line in lines()] == ["shown"] * 4


def test_debug_does_not_make_uvicorn_noisier(lines):
    uvicorn.Config("unused:app")
    _configure(level="DEBUG")
    logging.getLogger("uvicorn.error").debug("hidden")
    get_logger("test.debug").debug("shown")
    assert _only(lines())["event"] == "shown"


class _Terminal(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.mark.parametrize("stream", [io.StringIO, _Terminal])
def test_the_console_format(stream):
    out = stream()
    configure_logging(LoggingSettings(format="console"), stream=out)
    get_logger("test.console").info("thing.done", count=2)
    logging.getLogger("test.console").info("plain")
    try:
        raise ValueError("broken")
    except ValueError:
        logging.getLogger("test.console").exception("failed")
    written = out.getvalue()
    assert ("\x1b[" in written) is out.isatty()
    if not out.isatty():
        first, second, third, *trace = written.splitlines()
        assert "[info" in first
        assert "thing.done" in first
        assert "[test.console]" in first
        assert "count=2" in first
        assert "plain" in second
        assert "[test.console]" in second
        assert "failed" in third
        assert trace[0] == "Traceback (most recent call last):"
        assert trace[-1] == "ValueError: broken"


def test_caplog_sees_both_kinds(caplog):
    _configure()
    get_logger("test.caplog").info("one")
    logging.getLogger("test.caplog").info("two")
    first, second = (r for r in caplog.records if r.name == "test.caplog")
    assert first.msg["event"] == "one"
    assert second.getMessage() == "two"


def test_the_app_logs_to_stdout(capsys):
    config = uvicorn.Config("conda_server.app:create_app", factory=True)
    config.load()
    capsys.readouterr()
    logging.getLogger("uvicorn.error").info("ready")
    get_logger("test.app").info("event")
    captured = capsys.readouterr()
    assert [json.loads(line)["event"] for line in captured.out.splitlines()] == ["ready", "event"]
    assert captured.err == ""


def test_a_commands_output_is_free_of_log_lines(tmp_path, monkeypatch):
    async def _log(session, name):
        get_logger("test.cli").info("one")
        logging.getLogger("test.cli").info("two")
        print("result", file=sys.stdout)
        raise cli.typer.Exit(code=0)

    monkeypatch.setenv("CONDA_SERVER_DATABASE__URL", f"sqlite+aiosqlite:///{tmp_path / 'cli.db'}")
    monkeypatch.setattr(cli, "_resolve_channel", _log)
    reset_settings()
    try:
        result = CliRunner().invoke(cli.app, ["channel", "members", "a"])
    finally:
        reset_settings()
    assert result.stdout == "result\n"
    assert [json.loads(line)["event"] for line in result.stderr.splitlines()] == ["one", "two"]
