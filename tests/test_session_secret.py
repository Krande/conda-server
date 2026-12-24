"""The server refuses to sign session cookies with a guessable secret."""

from __future__ import annotations

import os
import subprocess
import sys
import traceback
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conda_server.app import create_app
from conda_server.config import AuthSettings, get_settings, reset_settings

ROOT = Path(__file__).resolve().parents[1]
DEFAULT = "change-me-in-production"
SECRET = "CONDA_SERVER_AUTH__SESSION_SECRET"
HTTPS_ONLY = "CONDA_SERVER_AUTH__SESSION_HTTPS_ONLY"
WARNING = "weak session secret"


@pytest.fixture(autouse=True)
def _fresh_settings(monkeypatch, tmp_path):
    """No conda-server.toml of the checkout, and no settings left behind."""
    monkeypatch.chdir(tmp_path)
    reset_settings()
    yield
    reset_settings()


def _configure(monkeypatch, secret: str | None, https_only: str | None) -> None:
    for name, value in ((SECRET, secret), (HTTPS_ONLY, https_only)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.mark.parametrize("https_only", [None, "true"])
@pytest.mark.parametrize(
    "secret", [None, DEFAULT, "", "k" * 31], ids=["unset", "default", "empty", "31"]
)
def test_weak_secret_stops_the_server(monkeypatch, secret, https_only):
    _configure(monkeypatch, secret, https_only)
    with pytest.raises(RuntimeError) as caught:
        create_app()
    message = str(caught.value)
    for part in (SECRET, "auth.session_secret", "openssl rand -hex 32", "session_https_only=false"):
        assert part in message


@pytest.mark.parametrize("secret", [DEFAULT, "Zq7-" * 7 + "Zq7"])
def test_refusal_does_not_show_the_secret(monkeypatch, capsys, secret):
    _configure(monkeypatch, secret, "true")
    with pytest.raises(RuntimeError) as caught:
        create_app()
    # From create_app on: this function's own frame holds the secret.
    frames = traceback.StackSummary.extract(
        traceback.walk_tb(caught.value.__traceback__.tb_next), capture_locals=True
    )
    shown = str(caught.value) + "".join(frames.format())
    out, err = capsys.readouterr()
    assert secret not in shown + out + err


def test_settings_repr_does_not_show_the_secret():
    assert "k" * 32 not in repr(AuthSettings(session_secret="k" * 32))


@pytest.mark.parametrize("https_only", [None, "true", "false"])
def test_long_secret_starts_without_a_warning(monkeypatch, capsys, https_only):
    _configure(monkeypatch, "k" * 32, https_only)
    create_app()
    out, err = capsys.readouterr()
    assert WARNING not in out + err


@pytest.mark.parametrize("secret", [None, "", "Zq7-" * 7 + "Zq7"], ids=["default", "empty", "31"])
def test_weak_secret_over_http_starts_with_one_warning(monkeypatch, capsys, secret):
    _configure(monkeypatch, secret, "false")
    create_app()
    out, err = capsys.readouterr()
    assert (out + err).count(WARNING) == 1
    assert (secret or DEFAULT) not in out + err


def test_cli_command_runs_without_a_secret(monkeypatch, tmp_path):
    from conda_server.cli import app as cli

    _configure(monkeypatch, None, None)
    env = {**os.environ, "CONDA_SERVER_DATABASE__URL": f"sqlite+aiosqlite:///{tmp_path}/cli.db"}

    # migrations/env.py loads the settings, as the chart's migration Job does.
    migrated = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert migrated.returncode == 0, migrated.stderr

    listed = subprocess.run(
        [
            sys.executable,
            "-c",
            "from conda_server.cli import app; app()",
            "channel",
            "members",
            "no-such-channel",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert "channel not found" in listed.stdout, listed.stderr

    assert CliRunner().invoke(cli, ["version"]).exit_code == 0
    auth = get_settings().auth
    assert (auth.session_secret, auth.session_https_only) == (DEFAULT, True)
