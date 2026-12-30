"""Where the settings come from: prefixed variables and conda-server.toml only."""

from __future__ import annotations

import json
import os

import pytest
from pydantic import BaseModel, ValidationError

from conda_server.config import Settings

# Section path -> a value other than the default, for each of its fields.
SECTIONS = {
    "database": {
        "url": "sqlite+aiosqlite:///./other.db",
        "echo": True,
        "pool_size": 7,
        "max_overflow": 8,
    },
    "storage": {
        "backend": "s3",
        "url": "s3://bucket",
        "region": "region-1",
        "access_key_id": "key-id",
        "secret_access_key": "key",
        "endpoint": "https://s3.example.com",
        "presign_ttl_seconds": 60,
    },
    "auth": {
        "session_secret": "k" * 32,
        "session_https_only": False,
        "initial_admins": ["admin@example.com"],
    },
    "auth.oidc": {
        "issuer": "https://idp.example.com/",
        "client_id": "client",
        "client_secret": "client-key",
        "scopes": ["openid"],
        "trust_unverified_email": True,
    },
    "logging": {"level": "DEBUG", "format": "console"},
    "upload": {"max_file_bytes": 1, "max_total_bytes": 2},
    "cleanup": {
        "import_job_ttl_days": 1,
        "interval_seconds": 2,
        "about_backfill_per_sweep": 3,
    },
    "upstream": {"allowed_internal": ["a.example"]},
}
FIELDS = [(section, field) for section, fields in SECTIONS.items() for field in fields]


def _section(settings: BaseModel, path: str) -> BaseModel:
    for name in path.split("."):
        settings = getattr(settings, name)
    return settings


def _variable(section: str, field: str) -> str:
    return "__".join(["CONDA_SERVER_" + section.replace(".", "__"), field]).upper()


def _text(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value)


@pytest.fixture(autouse=True)
def toml(monkeypatch, tmp_path):
    """An empty environment and directory; returns a writer of conda-server.toml."""
    for name in list(os.environ):
        if name.upper().startswith("CONDA_SERVER_"):
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    return (tmp_path / "conda-server.toml").write_text


def test_every_field_is_listed_here():
    for path, fields in SECTIONS.items():
        model = type(_section(Settings(), path))
        assert set(fields) == set(model.model_fields) - {"oidc"}


@pytest.mark.parametrize(("section", "field"), FIELDS)
def test_unprefixed_variable_is_ignored(monkeypatch, section, field):
    default = getattr(_section(Settings(), section), field)
    monkeypatch.setenv(field.upper(), _text(SECTIONS[section][field]))
    assert getattr(_section(Settings(), section), field) == default


@pytest.mark.parametrize("section", SECTIONS)
def test_unprefixed_variables_do_not_complete_a_section(monkeypatch, section):
    """A section with one prefixed value keeps the defaults of its other fields."""
    defaults = _section(Settings(), section).model_dump()
    first, *others = SECTIONS[section]
    monkeypatch.setenv(_variable(section, first), _text(SECTIONS[section][first]))
    for field in others:
        monkeypatch.setenv(field.upper(), _text(SECTIONS[section][field]))
    expected = {**defaults, first: SECTIONS[section][first]}
    assert _section(Settings(), section).model_dump() == expected


@pytest.mark.parametrize(("section", "field"), FIELDS)
def test_prefixed_variable_is_read(monkeypatch, section, field):
    value = SECTIONS[section][field]
    monkeypatch.setenv(_variable(section, field), _text(value))
    assert getattr(_section(Settings(), section), field) == value


def test_environment_and_toml_merge_within_a_section(monkeypatch, toml):
    toml(
        """
        [auth]
        session_secret = "from-toml"
        initial_admins = ["toml@example.com"]
        [auth.oidc]
        issuer = "https://toml.example.com/"
        client_id = "from-toml"
        """
    )
    monkeypatch.setenv("CONDA_SERVER_AUTH__INITIAL_ADMINS", '["env@example.com"]')
    monkeypatch.setenv("CONDA_SERVER_AUTH__OIDC__CLIENT_ID", "from-env")
    auth = Settings().auth
    assert auth.session_secret == "from-toml"
    assert auth.initial_admins == ["env@example.com"]
    assert auth.oidc.issuer == "https://toml.example.com/"
    assert auth.oidc.client_id == "from-env"


@pytest.mark.parametrize("section", [s for s in SECTIONS if s != "upstream"])
def test_mistyped_key_is_refused(monkeypatch, toml, section):
    monkeypatch.setenv(_variable(section, "typo"), "x")
    with pytest.raises(ValidationError, match=rf"{section}\.typo\n.*Extra inputs"):
        Settings()
    monkeypatch.delenv(_variable(section, "typo"))
    toml(f'[{section}]\ntypo = "x"\n')
    with pytest.raises(ValidationError, match=rf"{section}\.typo\n.*Extra inputs"):
        Settings()
