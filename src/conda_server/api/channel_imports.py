"""Importing packages from an upstream channel: preview, start, progress.

The work itself runs in ``conda_server.import_job``. ``api.channels``
includes this router in its own, which adds the ``/channels`` prefix.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from conda_server.auth import current_user, require_channel_writer
from conda_server.db import SessionDep
from conda_server.import_job import _get_or_create_package_row, _run_import_job
from conda_server.import_preview import (
    PreviewItem,
    PreviewProcessFailed,
    PreviewUnavailable,
    PreviewUnsolvable,
    solve_in_process,
)
from conda_server.issue_report import report_exception
from conda_server.issue_report.middleware import route_of
from conda_server.logging import get_logger
from conda_server.mirror_listing import parse_conda_filename
from conda_server.models import Channel, ImportJob, Package, PackageVersion, User
from conda_server.package_values import check_package_name
from conda_server.publish import VALID_SUBDIRS

router = APIRouter()
log = get_logger(__name__)


class ImportItem(BaseModel):
    subdir: str = Field(..., max_length=32)
    # Postgres can't store a NUL character, not even in the job's progress.
    filename: str = Field(..., max_length=512, pattern=r"^[^\x00]*$")


class ImportRequest(BaseModel):
    upstream_url: str = Field(..., max_length=512, pattern=r"^https?://")
    # Cap is sized for full transitive closures (ada-py + scipy stack
    # easily clears 200 entries), not the user's initial pick.
    packages: list[ImportItem] = Field(..., min_length=1, max_length=2000)
    # Extra subdirs to load into the solver. Required when the operator
    # picks a noarch package whose deps are platform-specific (e.g.
    # noarch ada-py depending on h5py): the UI presents a toggle group
    # so the operator picks which platforms' transitive deps to import.
    # Empty list = "deps are resolvable from the picked packages' own
    # subdirs only" (true for purely platform-specific picks).
    target_platforms: list[str] = Field(default_factory=list, max_length=10)


class PreviewResult(BaseModel):
    upstream_url: str
    direct_requested: list[PreviewItem]
    transitive_new: list[PreviewItem]
    transitive_satisfied_locally: list[PreviewItem]
    total_new_bytes: int


@router.post("/{name}/import/preview", response_model=PreviewResult)
async def import_preview(
    name: str,
    payload: ImportRequest,
    request: Request,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_writer)],
) -> PreviewResult:
    """Resolve the dependency closure for an import request without persisting.

    Builds an exact-pin MatchSpec for each requested ``(name, version,
    build)`` (parsed from the filename), then runs ``rattler.solve``
    against the upstream channel, in a process of its own with a memory
    limit (see ``conda_server.import_preview``). The resulting
    ``RepoDataRecord`` set is the full transitive closure including
    dependencies the operator didn't pick. Each record is then
    categorised against the target channel's existing rows:

    - ``direct_requested``: the files the operator picked.
    - ``transitive_new``: deps that aren't in this channel yet — the
      ones an "Import all" would actually fetch.
    - ``transitive_satisfied_locally``: deps already present.

    Mirror channels are rejected for the same reason as ``import``.

    Network egress: the upstream's repodata is fetched through
    ``UpstreamRepodata`` in that process, which refuses non-public addresses.
    It is kept for the solves of this request and dropped afterwards.
    """
    _ = name, user
    if channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot import into a mirror channel",
        )

    upstream_url = payload.upstream_url.rstrip("/")

    # Each item becomes (spec_str, pick_subdir). We need pick_subdir per
    # entry so noarch picks fan out across target_platforms while a
    # linux-64 pick stays scoped to linux.
    spec_jobs: list[tuple[str, str]] = []
    for item in payload.packages:
        if item.subdir not in VALID_SUBDIRS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"invalid subdir {item.subdir!r}",
            )
        parsed = parse_conda_filename(item.filename)
        if parsed is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"unparseable filename {item.filename!r}",
            )
        spec_name, spec_version, spec_build = parsed
        # MatchSpec exact-triple form is space-separated. Using "=="
        # for the version pin leaves a leading "=" attached to the
        # build string, which rattler rejects as an invalid character.
        spec_jobs.append((f"{spec_name} =={spec_version} {spec_build}", item.subdir))

    for plat in payload.target_platforms:
        if plat not in VALID_SUBDIRS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"invalid target platform {plat!r}",
            )

    # Solve once per (spec, target_subdir). Calling rattler.solve with
    # multiple host platforms in one shot picks ONE platform's worth of
    # deps (constrained by virtual packages) — for noarch picks that
    # produced a non-deterministic mix of linux + win deps. We instead
    # iterate explicitly: for a noarch pick, run the solve once per
    # target platform so the union covers every requested platform's
    # full closure.
    noarch_targets = payload.target_platforms or ["linux-64"]
    solves = [
        (spec, target_subdir)
        for spec, pick_subdir in spec_jobs
        for target_subdir in (noarch_targets if pick_subdir == "noarch" else [pick_subdir])
    ]

    async def disconnected() -> None:
        while (await request.receive())["type"] != "http.disconnect":
            pass

    # A refused address or answer is turned into 400 or 502 by the app's handlers.
    try:
        records = await solve_in_process(upstream_url, solves, disconnected())
    except PreviewUnsolvable as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except PreviewUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except PreviewProcessFailed as exc:
        log.exception("import.preview_failed", upstream=upstream_url)
        report_exception(exc, kind="request", where=route_of(request.scope))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="the import preview failed in the server; the server's log says why",
        ) from exc

    direct_set = {(p.subdir, p.filename) for p in payload.packages}
    existing_result = await session.execute(
        select(PackageVersion.subdir, PackageVersion.filename)
        .join(Package, Package.id == PackageVersion.package_id)
        .where(Package.channel_id == channel.id)
    )
    existing = {(s, f) for s, f in existing_result}

    direct: list[PreviewItem] = []
    transitive_new: list[PreviewItem] = []
    transitive_existing: list[PreviewItem] = []
    total_new_bytes = 0

    for record in records:
        key = (record.subdir, record.filename)
        if key in direct_set:
            direct.append(record)
        elif key in existing:
            transitive_existing.append(record)
        else:
            transitive_new.append(record)
            total_new_bytes += record.size or 0

    return PreviewResult(
        upstream_url=upstream_url,
        direct_requested=direct,
        transitive_new=transitive_new,
        transitive_satisfied_locally=transitive_existing,
        total_new_bytes=total_new_bytes,
    )


# Track in-flight import-runner tasks so they're not garbage-collected
# before the runner finishes. asyncio.create_task only holds a weak ref
# from the outside, and a task that nothing strong-refs can be cancelled
# unexpectedly. This set is purely about lifetime; the runner self-
# removes its entry on completion.
_RUNNING_IMPORTS: set[asyncio.Task[None]] = set()


class ImportJobOut(BaseModel):
    id: int
    channel: str
    upstream_url: str
    status: str
    total_count: int
    completed_count: int
    failed_count: int
    written_bytes: int
    current_filename: str | None
    error: str | None
    results: list[dict[str, Any]]
    created_at: datetime
    finished_at: datetime | None


def _job_to_out(job: ImportJob, channel_name: str) -> ImportJobOut:
    return ImportJobOut(
        id=job.id,
        channel=channel_name,
        upstream_url=job.upstream_url,
        status=job.status,
        total_count=job.total_count,
        completed_count=job.completed_count,
        failed_count=job.failed_count,
        written_bytes=job.written_bytes,
        current_filename=job.current_filename,
        error=job.error,
        results=list(job.results or []),
        created_at=job.created_at,
        finished_at=job.finished_at,
    )


@router.post("/{name}/import", status_code=status.HTTP_202_ACCEPTED)
async def import_packages(
    name: str,
    payload: ImportRequest,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_writer)],
) -> dict[str, Any]:
    """Enqueue an import-from-upstream job and return its id.

    The HTTP request returns immediately with the new ``ImportJob`` row
    in ``pending`` state; the actual fetch + validate + store work runs
    in a background task that updates ``completed_count`` /
    ``written_bytes`` / ``results`` as it goes. Clients poll
    ``GET /channels/{name}/import/jobs/{id}`` until ``status`` is
    terminal (``completed`` or ``failed``).

    Mirror channels are rejected — an open mirror already proxies
    everything, importing on top wouldn't make sense.
    """
    _ = name
    if channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot import into a mirror channel",
        )

    upstream_url = payload.upstream_url.rstrip("/")

    job = ImportJob(
        channel_id=channel.id,
        user_id=user.id,
        upstream_url=upstream_url,
        status="pending",
        total_count=len(payload.packages),
        results=[],
    )
    session.add(job)
    await session.commit()
    await session.refresh(job)

    # Pre-create Package rows for every distinct name in the payload.
    # The parallel runner inserts PackageVersion rows but never touches
    # the Package table — keeps us off the (channel_id, name) unique
    # constraint when two parallel workers would otherwise race.
    distinct_names: set[str] = set()
    for item in payload.packages:
        parsed = parse_conda_filename(item.filename)
        # A name no row can hold fails its own item in the job, not the request.
        with contextlib.suppress(ValueError):
            if parsed is not None:
                check_package_name(parsed[0])
                distinct_names.add(parsed[0])
    for pkg_name in distinct_names:
        await _get_or_create_package_row(session, channel.id, pkg_name)
    await session.commit()

    items = [(it.subdir, it.filename) for it in payload.packages]
    task = asyncio.create_task(
        _run_import_job(
            job_id=job.id,
            channel_id=channel.id,
            channel_name=channel.name,
            user_email=user.email,
            upstream_url=upstream_url,
            items=items,
        )
    )
    _RUNNING_IMPORTS.add(task)
    task.add_done_callback(_RUNNING_IMPORTS.discard)

    log.info(
        "import.job_enqueued",
        job_id=job.id,
        channel=channel.name,
        upstream=upstream_url,
        count=len(items),
        user=user.email,
    )
    return {
        "job_id": job.id,
        "channel": channel.name,
        "upstream_url": upstream_url,
        "status_url": f"/api/channels/{channel.name}/import/jobs/{job.id}",
    }


@router.get(
    "/{name}/import/jobs/{job_id}",
    response_model=ImportJobOut,
)
async def get_import_job(
    name: str,
    job_id: int,
    session: SessionDep,
    channel: Annotated[Channel, Depends(require_channel_writer)],
) -> ImportJobOut:
    """Progress + final results for an import job. Polled by the UI."""
    _ = name
    result = await session.execute(
        select(ImportJob).where(
            ImportJob.id == job_id,
            ImportJob.channel_id == channel.id,
        )
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="import job not found",
        )
    return _job_to_out(job, channel.name)
