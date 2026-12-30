"""Importing packages from an upstream channel: preview, start, progress.

The work itself runs in ``conda_server.import_job``. ``api.channels``
includes this router in its own, which adds the ``/channels`` prefix.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt
import pathlib
import tempfile
from datetime import datetime
from typing import Annotated, Any

import rattler
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from conda_server.auth import current_user, require_channel_writer
from conda_server.db import SessionDep
from conda_server.import_job import _get_or_create_package_row, _run_import_job
from conda_server.logging import get_logger
from conda_server.mirror_listing import parse_conda_filename
from conda_server.models import Channel, ImportJob, Package, PackageVersion, User
from conda_server.package_values import check_package_name
from conda_server.publish import VALID_SUBDIRS, package_name_str
from conda_server.upstream_repodata import UpstreamRepodata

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


class PreviewItem(BaseModel):
    name: str
    version: str
    build: str
    subdir: str
    filename: str
    size: int | None
    depends: list[str]


class PreviewResult(BaseModel):
    upstream_url: str
    direct_requested: list[PreviewItem]
    transitive_new: list[PreviewItem]
    transitive_satisfied_locally: list[PreviewItem]
    total_new_bytes: int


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


def _virtual_packages_for(subdirs: set[str]) -> list[rattler.GenericVirtualPackage]:
    """Pick a virtual-package set covering every subdir in the request."""
    out: list[rattler.GenericVirtualPackage] = []
    seen: set[tuple[str, str, str]] = set()
    for subdir in subdirs:
        for triple in _VIRTUAL_PACKAGE_FAKES.get(subdir, []):
            if triple in seen:
                continue
            seen.add(triple)
            name, version, build = triple
            out.append(
                rattler.GenericVirtualPackage(
                    rattler.PackageName(name),
                    rattler.Version(version),
                    rattler.BuildString(build),
                )
            )
    return out


# rattler.solve wants a Gateway. The upstream's repodata comes from an
# UpstreamRepodata source, which the gateway doesn't cache, so this one stays
# empty; its directory is under the temp directory so TMPDIR moves it.
_GATEWAY: rattler.Gateway | None = None
_GATEWAY_CACHE_DIR = pathlib.Path(tempfile.gettempdir()) / "rattler-cache"


def _get_solver_gateway() -> rattler.Gateway:
    global _GATEWAY
    if _GATEWAY is None:
        _GATEWAY_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _GATEWAY = rattler.Gateway(cache_dir=_GATEWAY_CACHE_DIR)
    return _GATEWAY


@router.post("/{name}/import/preview", response_model=PreviewResult)
async def import_preview(
    name: str,
    payload: ImportRequest,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_writer)],
) -> PreviewResult:
    """Resolve the dependency closure for an import request without persisting.

    Builds an exact-pin MatchSpec for each requested ``(name, version,
    build)`` (parsed from the filename), then runs ``rattler.solve``
    against the upstream channel. The resulting ``RepoDataRecord`` set
    is the full transitive closure including dependencies the operator
    didn't pick. Each record is then categorised against the target
    channel's existing rows:

    - ``direct_requested``: the files the operator picked.
    - ``transitive_new``: deps that aren't in this channel yet — the
      ones an "Import all" would actually fetch.
    - ``transitive_satisfied_locally``: deps already present.

    Mirror channels are rejected for the same reason as ``import``.

    Network egress: the upstream's repodata is fetched through
    ``UpstreamRepodata``, which refuses non-public addresses. It is kept for
    the solves of this request and dropped afterwards.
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

    try:
        gateway = _get_solver_gateway()
    except OSError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"can't create rattler cache dir: {exc}",
        ) from exc

    # Solve once per (spec, target_subdir). Calling rattler.solve with
    # multiple host platforms in one shot picks ONE platform's worth of
    # deps (constrained by virtual packages) — for noarch picks that
    # produced a non-deterministic mix of linux + win deps. We instead
    # iterate explicitly: for a noarch pick, run the solve once per
    # target platform so the union covers every requested platform's
    # full closure.
    records: list[Any] = []
    seen: set[tuple[str, str]] = set()
    with UpstreamRepodata(upstream_url) as source:
        for spec, pick_subdir in spec_jobs:
            if pick_subdir == "noarch":
                target_subdirs = list(payload.target_platforms) or ["linux-64"]
            else:
                target_subdirs = [pick_subdir]

            for target_subdir in target_subdirs:
                solve_subdirs = {target_subdir, "noarch"}
                virtuals = _virtual_packages_for({target_subdir})
                try:
                    batch = await rattler.solve(
                        sources=[source],
                        specs=[spec],
                        gateway=gateway,
                        platforms=sorted(solve_subdirs),
                        virtual_packages=virtuals,
                        timeout=_dt.timedelta(seconds=60),
                    )
                except Exception as exc:
                    if source.refused is not None:
                        raise source.refused from exc
                    # rattler raises a SolverError with a structured "no
                    # candidates" message — surface it verbatim, prefixed
                    # with the failing spec + platform so the UI can
                    # pinpoint which pick broke.
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=(f"solve failed for {spec!r} on {target_subdir}: {exc}"),
                    ) from exc
                for r in batch:
                    key = (r.subdir, r.file_name)
                    if key in seen:
                        continue
                    seen.add(key)
                    records.append(r)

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

    for r in records:
        item = PreviewItem(
            name=package_name_str(r.name),
            version=str(r.version),
            build=str(r.build),
            subdir=r.subdir,
            filename=r.file_name,
            size=r.size,
            depends=list(r.depends or []),
        )
        key = (r.subdir, r.file_name)
        if key in direct_set:
            direct.append(item)
        elif key in existing:
            transitive_existing.append(item)
        else:
            transitive_new.append(item)
            if r.size:
                total_new_bytes += r.size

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
