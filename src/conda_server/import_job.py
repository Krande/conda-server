"""The background job that copies packages from an upstream channel."""

from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt
import os
import tempfile
from datetime import datetime
from typing import Any

import httpx
import rattler
from sqlalchemy import select

from conda_server import audit
from conda_server.config import get_settings
from conda_server.db import get_sessionmaker
from conda_server.indexer import apply_about
from conda_server.issue_report import report_exception
from conda_server.jobs import _live_job
from conda_server.logging import get_logger
from conda_server.metrics import UPLOAD_BYTES, UPLOADS_TOTAL
from conda_server.mirror_listing import parse_conda_filename
from conda_server.models import Channel, ImportJob, Package, PackageVersion, User
from conda_server.package_about import read_package_about
from conda_server.package_values import check_package_values
from conda_server.publish import (
    UPLOAD_CHUNK,
    VALID_SUBDIRS,
    ChannelGone,
    channel_is_gone,
    package_name_str,
    run_reindex_by_name,
)
from conda_server.storage import get_storage
from conda_server.upstream_client import get_upstream_client

log = get_logger(__name__)

# How many upstream packages we fetch concurrently per import job.
# Tuned for a modest single-node deployment: bounded enough that one big import
# doesn't saturate egress + connection pools, parallel enough that an
# 880 MB / ~50-file conda-forge dep closure finishes in tens of seconds
# instead of minutes. Bump if upstream + storage tier can take it.
_IMPORT_CONCURRENCY = 4


async def _run_import_job(
    *,
    job_id: int,
    channel_id: int,
    channel_name: str,
    user_email: str | None,
    upstream_url: str,
    items: list[tuple[str, str]],
) -> None:
    """Background runner for a single import job.

    Owns its own sessions (the request that created the job is long
    gone). Downloads up to ``_IMPORT_CONCURRENCY`` files in parallel,
    each in its own AsyncSession (SQLAlchemy AsyncSession isn't safe
    to share across coroutines). Updates the job row periodically.
    """
    sm = get_sessionmaker()
    upload_cfg = get_settings().upload
    storage = get_storage()
    client = get_upstream_client()

    # Mark the job running. A separate session — committed quickly so
    # the GET status endpoint can pick it up.
    async with sm() as s:
        job = await _live_job(s, ImportJob, job_id, channel_name)
        if job is None:
            log.warning("import.job_missing", job_id=job_id)
            return
        job.status = "running"
        await s.commit()

    sem = asyncio.Semaphore(_IMPORT_CONCURRENCY)
    progress_lock = asyncio.Lock()  # serialise writes to the job row.

    async def _record_progress(
        *,
        entry: dict[str, Any],
        ok: bool,
        written: int,
    ) -> None:
        async with progress_lock, sm() as s:
            j = await _live_job(s, ImportJob, job_id, channel_name)
            if j is None:
                return
            j.results = [*list(j.results or []), entry]
            if ok:
                j.completed_count += 1
                j.written_bytes += written
            else:
                j.failed_count += 1
            # Most recent filename touched — useful as a "now fetching X" hint.
            j.current_filename = entry.get("filename")
            await s.commit()

    async def _process(item: tuple[str, str]) -> None:
        subdir, filename = item
        entry: dict[str, Any] = {"filename": filename, "subdir": subdir}
        async with sem:
            try:
                async with sm() as s:
                    chan = await s.get(Channel, channel_id)
                    if chan is None or chan.name != channel_name:
                        raise ChannelGone(f"channel {channel_name!r} was deleted")
                    written = await _import_one_package(
                        client=client,
                        upstream_url=upstream_url,
                        channel=chan,
                        storage=storage,
                        session=s,
                        subdir=subdir,
                        filename=filename,
                        entry=entry,
                        max_file_bytes=upload_cfg.max_file_bytes,
                        # Per-file cap only — aggregate is enforced via job
                        # quota at preview time. Pass the per-file cap as
                        # the per-call max_total too, since each call has
                        # its own session and we don't track running totals
                        # across the parallel workers.
                        max_total_bytes=upload_cfg.max_file_bytes,
                    )
                    if user_email:
                        # Re-fetch the actor so audit.record has a User row
                        # bound to this session.
                        actor_q = await s.execute(select(User).where(User.email == user_email))
                        actor = actor_q.scalar_one_or_none()
                        if actor is not None:
                            await audit.record(
                                s,
                                actor,
                                "package.import",
                                channel_name=channel_name,
                                target=filename,
                                meta={
                                    "subdir": subdir,
                                    "size": written,
                                    "upstream": upstream_url,
                                    "job_id": job_id,
                                },
                            )
                    # The channel may have gone during the download, and
                    # its id to a new one.
                    if await _live_job(s, ImportJob, job_id, channel_name) is None:
                        raise ChannelGone(f"channel {channel_name!r} was deleted")
                    await s.commit()
                await _record_progress(entry=entry, ok=True, written=written)
            except Exception as exc:
                if await channel_is_gone(channel_name):
                    return
                # ValueError is a refused or unreachable upstream file,
                # reported in the job's results; anything else is ours.
                if not isinstance(exc, ValueError):
                    report_exception(exc, kind="import", where="import package")
                entry.setdefault("status", "error")
                entry["error"] = str(exc)
                await _record_progress(entry=entry, ok=False, written=0)

    try:
        await asyncio.gather(*(_process(it) for it in items))
        # Reindex once at the end — the workers added rows in parallel
        # and we only want one repodata regen per job. Until it succeeds
        # the imported packages are stored but not listed, so a failure
        # here fails the job rather than reporting it completed.
        try:
            outcome = await run_reindex_by_name(channel_name, get_storage())
        except Exception as exc:
            raise _ImportReindexFailed(
                f"packages stored but reindex failed: {exc}; run reindex"
            ) from exc
        if outcome is None:
            log.info("import.channel_deleted", job_id=job_id, channel=channel_name)
            return
        async with sm() as s:
            j = await _live_job(s, ImportJob, job_id, channel_name)
            if j is not None:
                # Partial success is still "completed"; callers inspect
                # failed_count and per-item results to see what broke.
                j.status = "completed"
                j.finished_at = _dt.datetime.now(_dt.UTC)
                await s.commit()
        log.info(
            "import.job_completed",
            job_id=job_id,
            channel=channel_name,
            completed=len(items),
        )
    except Exception as exc:
        if await channel_is_gone(channel_name):
            log.info("import.channel_deleted", job_id=job_id, channel=channel_name)
            return
        report_exception(exc, kind="import", where="import job")
        log.exception(
            "import.job_failed",
            job_id=job_id,
            channel=channel_name,
        )
        async with sm() as s:
            j = await _live_job(s, ImportJob, job_id, channel_name)
            if j is not None:
                j.status = "failed"
                j.error = str(exc)[:_JOB_ERROR_MAX]
                j.finished_at = _dt.datetime.now(_dt.UTC)
                await s.commit()


#: Length of ``ImportJob.error``.
_JOB_ERROR_MAX = 2048


class _ImportReindexFailed(Exception):
    """The import's packages were stored, but the closing reindex failed."""


async def _import_one_package(
    *,
    client: httpx.AsyncClient,
    upstream_url: str,
    channel: Channel,
    storage,
    session,
    subdir: str,
    filename: str,
    entry: dict[str, Any],
    max_file_bytes: int,
    max_total_bytes: int,
) -> int:
    """Pull one .conda from upstream and persist it. Returns bytes written.

    Side-effects: writes the object to storage, inserts/updates the
    Package + PackageVersion rows in the open session. The session is
    committed by the caller after iterating the batch.
    """
    if subdir not in VALID_SUBDIRS:
        raise ValueError(f"invalid subdir {subdir!r}")
    if "/" in filename or ".." in filename or not filename:
        raise ValueError("invalid filename")
    if not filename.endswith((".conda", ".tar.bz2")):
        raise ValueError("unsupported format (expected .conda or .tar.bz2)")
    if parse_conda_filename(filename) is None:
        raise ValueError("filename must be <name>-<version>-<build>.<conda|tar.bz2>")

    key = f"{channel.storage_prefix.strip('/')}/{subdir}/{filename}"
    existing_meta = await storage.head(key)
    if existing_meta is not None:
        raise ValueError("already present in this channel")

    upstream_object_url = f"{upstream_url}/{subdir}/{filename}"

    suffix = ".conda" if filename.endswith(".conda") else ".tar.bz2"
    fd, tmp_path = tempfile.mkstemp(suffix=suffix)
    try:
        spooled = 0
        try:
            async with client.stream("GET", upstream_object_url) as resp:
                if resp.status_code == 404:
                    raise ValueError("upstream returned 404")
                if resp.status_code >= 400:
                    raise ValueError(f"upstream returned {resp.status_code}")
                with os.fdopen(fd, "wb") as tmp:
                    async for chunk in resp.aiter_bytes(UPLOAD_CHUNK):
                        spooled += len(chunk)
                        if spooled > max_file_bytes:
                            raise ValueError(
                                f"file exceeds {max_file_bytes // (1024 * 1024)} MiB limit"
                            )
                        if spooled > max_total_bytes:
                            raise ValueError("request exceeds aggregate upload limit")
                        tmp.write(chunk)
        except httpx.HTTPError as exc:
            raise ValueError(f"upstream fetch failed: {exc}") from exc

        try:
            index = rattler.IndexJson.from_package_archive(tmp_path)
        except Exception as exc:
            raise ValueError(f"cannot parse archive: {exc}") from exc

        # Validate the archive's metadata matches what the operator
        # asked for — protects against typo'd or malicious filenames.
        archive_subdir = index.subdir
        if archive_subdir != subdir:
            raise ValueError(f"archive declares subdir={archive_subdir!r}, expected {subdir!r}")
        parsed = parse_conda_filename(filename)
        assert parsed is not None  # validated above
        fn_name, fn_version, fn_build = parsed
        archive_name = package_name_str(index.name)
        if archive_name.lower() != fn_name.lower():
            raise ValueError(f"archive name={archive_name!r} disagrees with filename {fn_name!r}")
        if str(index.version) != fn_version:
            raise ValueError(
                f"archive version={str(index.version)!r} disagrees with filename {fn_version!r}"
            )
        # A BuildString never equals a str, whatever its text.
        archive_build = str(index.build)
        if archive_build != fn_build:
            raise ValueError(
                f"archive build={archive_build!r} disagrees with filename {fn_build!r}"
            )
        check_package_values(archive_name, index, filename)

        size = os.path.getsize(tmp_path)

        async def _chunks():
            with open(tmp_path, "rb") as f:
                while True:
                    c = f.read(UPLOAD_CHUNK)
                    if not c:
                        break
                    yield c

        content_type = "application/x-conda" if filename.endswith(".conda") else "application/x-tar"
        written = await storage.put_stream(
            key,
            _chunks(),
            content_type=content_type,
            content_disposition=f'attachment; filename="{filename}"',
            expected_size=spooled,
        )

        # Create rows inline so imported_from lands. The background
        # reindex will find these rows existing and update other fields
        # (sha/size from rattler-built repodata) without touching
        # imported_from — it's not in `_apply_version`'s field list.
        pkg = await _get_or_create_package_row(session, channel.id, fn_name)
        await session.flush()
        ts = int(index.timestamp.timestamp() * 1000) if getattr(index, "timestamp", None) else None
        version_row = PackageVersion(
            package_id=pkg.id,
            version=fn_version,
            build=fn_build,
            build_number=int(getattr(index, "build_number", 0) or 0),
            subdir=subdir,
            filename=filename,
            size=size,
            depends=list(getattr(index, "depends", []) or []),
            constrains=list(getattr(index, "constrains", []) or []),
            package_timestamp=(
                datetime.fromtimestamp(ts / 1000, tz=_dt.UTC) if ts is not None else None
            ),
            info={"name": fn_name, "version": fn_version, "build": fn_build},
            imported_from=upstream_object_url,
        )
        # The archive is already spooled locally for the index.json read,
        # so pulling info/about.json out of it costs one more seek into
        # the same file — no second fetch, no storage round-trip. Stamping
        # about_fetched_at here is also what stops the background reindex
        # from re-downloading the artifact: this row has no sha256 yet, so
        # the reindex will see it as "changed", and the stamp is how
        # _should_recapture_about tells that apart from replaced bytes.
        apply_about(version_row, read_package_about(tmp_path))
        session.add(version_row)

        UPLOADS_TOTAL.labels(channel=channel.name, subdir=subdir).inc()
        UPLOAD_BYTES.labels(channel=channel.name).inc(written)

        entry.update(
            {
                "status": "stored",
                "size": written,
                "name": fn_name,
                "version": fn_version,
                "build": fn_build,
                "imported_from": upstream_object_url,
            }
        )
        return written
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)


async def _get_or_create_package_row(session, channel_id: int, name: str) -> Package:
    """Mirror of indexer._get_or_create_package, scoped here to avoid an
    import cycle. Idempotent."""
    result = await session.execute(
        select(Package).where(Package.channel_id == channel_id, Package.name == name)
    )
    pkg = result.scalar_one_or_none()
    if pkg is None:
        pkg = Package(channel_id=channel_id, name=name)
        session.add(pkg)
        await session.flush()
    return pkg
