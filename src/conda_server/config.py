from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

StorageBackend = Literal["local", "s3", "azure", "gcs"]

# Public, so no secret at all: see check_session_secret in conda_server.auth.
DEFAULT_SESSION_SECRET = "change-me-in-production"


class Section(BaseModel):
    """A section of ``Settings``.

    A plain model, not ``BaseSettings``: that would also fill the section from
    unprefixed variables, such as ``URL`` or ``LEVEL``.
    """

    # A mistyped key is an error, not a setting that silently has no effect.
    model_config = ConfigDict(extra="forbid")


class DatabaseSettings(Section):
    url: str = "sqlite+aiosqlite:///./conda-server.db"
    echo: bool = False
    pool_size: int = 5
    max_overflow: int = 10


class StorageSettings(Section):
    backend: StorageBackend = "local"
    url: str = "./data"
    region: str | None = None
    access_key_id: str | None = None
    secret_access_key: str | None = None
    endpoint: str | None = None
    presign_ttl_seconds: int = 900


class OIDCSettings(Section):
    issuer: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    scopes: list[str] = Field(default_factory=lambda: ["openid", "email", "profile"])
    # Only for an issuer that never sends ``email_verified`` and doesn't let
    # people set their own address: anyone it gives an address listed in
    # ``auth.initial_admins`` becomes an admin.
    trust_unverified_email: bool = False


class AuthSettings(Section):
    # repr=False: the settings may be printed, for example in a traceback.
    session_secret: str = Field(default=DEFAULT_SESSION_SECRET, repr=False)
    session_https_only: bool = True
    oidc: OIDCSettings = Field(default_factory=OIDCSettings)
    initial_admins: list[str] = Field(default_factory=list)


class LoggingSettings(Section):
    level: str = "INFO"
    format: Literal["json", "console"] = "json"


class UploadSettings(Section):
    """Size caps for the admin upload endpoint.

    Defaults target "a conda package with reasonable prebuilt binaries".
    PyTorch-sized archives (~2 GiB) cross the per-file cap deliberately
    — if you need those, raise the limit explicitly rather than letting
    an unbounded upload fill Garage by accident.
    """

    # Per-file cap. Rejected with a per-file "error" in the response.
    max_file_bytes: int = 1 * 1024 * 1024 * 1024  # 1 GiB
    # Whole-request cap. Rejected with 413: before the body is read if its
    # Content-Length says so, else as soon as the files exceed it.
    max_total_bytes: int = 4 * 1024 * 1024 * 1024  # 4 GiB


class CleanupSettings(Section):
    """Periodic in-process maintenance sweeps.

    Runs as a background asyncio task in the API pod (not a separate
    worker). Intentionally only touches things the app itself created
    — orphan S3 multipart uploads belong to the bucket and should be
    handled with a bucket lifecycle rule, not an app-level cron.
    """

    # How long terminal ImportJob rows live before they're swept.
    # 0 disables the sweep (rows accumulate forever — useful for audit
    # builds that prefer to keep the full history).
    import_job_ttl_days: int = 30
    # Sweep cadence. The job prune is cheap (single DELETE statement), so
    # an hourly cycle is fine even if there's nothing to do.
    interval_seconds: int = 3600
    # Versions per channel, per sweep, to open for info/about.json
    # metadata that was never captured (see conda_server.backfill).
    #
    # Off by default, and deliberately so: unlike the prune above this
    # sweep downloads package archives from object storage, which costs
    # real bandwidth and, on metered storage, real money. Nobody should
    # discover it by upgrading. Set it to a small number to let a
    # channel fill its metadata in gradually, or leave it at 0 and use
    # the admin page button or the CLI when you want the work done.
    #
    # A useful value is small: at the default hourly cadence, 25 clears
    # 600 versions a day per channel without a visible bandwidth spike.
    about_backfill_per_sweep: int = 0


class MirrorSettings(Section):
    """Limits on what mirror channels fetch from their upstream."""

    # Cap on one fetched file, repodata and packages alike, in bytes as
    # stored. The largest packages of the big public channels are just under
    # 3 GiB, and the largest repodata.json is about 0.5 GB (December 2026).
    max_file_bytes: int = Field(default=5 * 1024 * 1024 * 1024, gt=0)  # 5 GiB


_HOST_NAME = re.compile(r"(?!-)[a-z0-9_-]+(\.[a-z0-9_-]+)*")
_NUMERIC_LABEL = re.compile(r"\d+|0x[0-9a-f]*")


class UpstreamSettings(BaseModel):
    """Limits on the upstream URLs users supply (browse, preview, import),
    and on the other hosts a mirror redirects to.

    A plain model, not ``BaseSettings``: as a section of ``Settings`` that
    would also read the unprefixed ``ALLOWED_INTERNAL`` variable.
    """

    # Host names and networks (CIDR, or a single address) those may lead
    # to although they aren't public. A name allows whatever it resolves to.
    allowed_internal: list[str] = Field(default_factory=list)

    @field_validator("allowed_internal")
    @classmethod
    def _check_entries(cls, entries: list[str]) -> list[str]:
        cleaned = [entry.strip().lower().rstrip(".") for entry in entries]
        for entry in cleaned:
            try:
                ipaddress.ip_network(entry)
                continue
            except ValueError as exc:
                reason = str(exc)
            # A name can't end in a number: that is a mistyped address.
            if not _HOST_NAME.fullmatch(entry) or _NUMERIC_LABEL.fullmatch(
                entry.rsplit(".", 1)[-1]
            ):
                raise ValueError(
                    f"{entry!r} is neither a host name (without scheme, port or wildcard; "
                    f"punycode if international) nor a network: {reason}"
                )
        return cleaned

    @property
    def networks(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        return [ipaddress.ip_network(e) for e in self.allowed_internal if not self._is_host(e)]

    @property
    def hosts(self) -> set[str]:
        return {e for e in self.allowed_internal if self._is_host(e)}

    @staticmethod
    def _is_host(entry: str) -> bool:
        try:
            ipaddress.ip_network(entry)
        except ValueError:
            return True
        return False


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CONDA_SERVER_",
        env_nested_delimiter="__",
        toml_file=("conda-server.toml",),
        extra="ignore",
    )

    host: str = "0.0.0.0"
    port: int = 8000
    base_url: str = "http://localhost:8000"

    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    auth: AuthSettings = Field(default_factory=AuthSettings)
    logging: LoggingSettings = Field(default_factory=LoggingSettings)
    upload: UploadSettings = Field(default_factory=UploadSettings)
    cleanup: CleanupSettings = Field(default_factory=CleanupSettings)
    upstream: UpstreamSettings = Field(default_factory=UpstreamSettings)
    mirror: MirrorSettings = Field(default_factory=MirrorSettings)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            env_settings,
            TomlConfigSettingsSource(settings_cls),
            dotenv_settings,
            file_secret_settings,
        )


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings()
    return _settings


def set_settings(settings: Settings) -> None:
    """Use ``settings`` instead of loading them."""
    global _settings
    _settings = settings


def reset_settings() -> None:
    global _settings
    _settings = None


def resolve_path(path: str) -> Path:
    return Path(path).expanduser().resolve()
