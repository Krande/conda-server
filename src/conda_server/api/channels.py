from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt
from datetime import datetime
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Request,
    status,
)
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from conda_server import audit
from conda_server.api import channel_imports
from conda_server.api.upload_body import (
    FILE_SCHEMA,
    FieldPart,
    UploadBody,
    missing_file,
    multipart_openapi,
    not_a_file,
)
from conda_server.auth import (
    AccessLevel,
    channel_access_level,
    current_user,
    current_user_optional,
    recheck_channel_writer,
    require_admin,
    require_channel_owner,
    require_channel_writer,
    visible_channel_or_404,
    visible_channels_stmt,
)
from conda_server.backfill import (
    DEFAULT_CONCURRENCY,
    BackfillStats,
    backfill_about_batch,
    count_pending,
)
from conda_server.channel_storage import (
    PrefixTaken,
    ensure_prefix_free,
    normalize_prefix,
    run_wipe,
    storage_prefix_lock,
)
from conda_server.config import get_settings
from conda_server.db import SessionDep, get_sessionmaker
from conda_server.issue_report import report_exception
from conda_server.jobs import _live_job, error_text
from conda_server.logging import get_logger
from conda_server.metrics import PACKAGE_DELETES
from conda_server.models import (
    Channel,
    ChannelMember,
    ChannelStorageWipe,
    MaintenanceJob,
    Package,
    PackageVersion,
    User,
)
from conda_server.publish import (
    MAX_STAGED_MEMORY,
    VALID_SUBDIRS,
    ChannelGone,
    MirrorChannel,
    PackageExists,
    StagedPackage,
    channel_is_gone,
    channel_write_lock,
    publish_staged,
    remove_records,
    require_channel,
    run_reindex_by_name,
    stage_one_package,
)
from conda_server.storage import get_storage

router = APIRouter(prefix="/channels", tags=["channels"])
log = get_logger(__name__)


class ChannelIn(BaseModel):
    name: str = Field(min_length=1, max_length=128, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_\-\.]*$")
    description: str | None = None
    private: bool = False
    storage_prefix: str | None = None
    mirror_url: str | None = Field(
        default=None,
        max_length=512,
        pattern=r"^https?://",
        description="Upstream channel URL for proxy/cache mode, e.g. https://conda.anaconda.org/conda-forge",
    )
    mirror_cache_seconds: int = Field(default=900, ge=0, le=86400)
    mirror_retention_days: int | None = Field(
        default=None,
        ge=1,
        le=3650,
        description="Mirror channels: days a fetched package is kept; null keeps it for good",
    )


class ChannelPatch(BaseModel):
    # Required, so that an empty body can't switch the retention off.
    mirror_retention_days: int | None = Field(ge=1, le=3650)

    model_config = {"extra": "forbid"}


class ChannelOut(BaseModel):
    id: int
    name: str
    description: str | None
    private: bool
    storage_prefix: str
    mirror_url: str | None
    mirror_cache_seconds: int
    mirror_retention_days: int | None
    # Caller's effective permission on this channel: reader | writer | owner
    # | admin | None. Lets the frontend render action buttons without a
    # second round-trip. None means the caller can't see this row, which
    # shouldn't happen in practice (we filter the listing first).
    my_role: str | None = None

    model_config = {"from_attributes": True}


class MemberIn(BaseModel):
    email: str = Field(min_length=3, max_length=255)
    role: str = Field(pattern=r"^(reader|writer|owner)$")


class MemberPatch(BaseModel):
    role: str = Field(pattern=r"^(reader|writer|owner)$")


class MemberOut(BaseModel):
    user_id: int
    email: str | None
    username: str | None
    role: str

    model_config = {"from_attributes": True}


def _channel_out(channel: Channel, my_role: str | None) -> ChannelOut:
    return ChannelOut(
        id=channel.id,
        name=channel.name,
        description=channel.description,
        private=channel.private,
        storage_prefix=channel.storage_prefix,
        mirror_url=channel.mirror_url,
        mirror_cache_seconds=channel.mirror_cache_seconds,
        mirror_retention_days=channel.mirror_retention_days,
        my_role=my_role,
    )


async def _batch_my_roles(session, user: User | None, channel_ids: list[int]) -> dict[int, str]:
    """Resolve the caller's role on each of the given channels in one query.

    For server-admin we don't hit the table — their level is ``"admin"``
    for everything. For anon we leave the dict empty and rely on the
    per-channel ``private=False`` fallback in _level_for_row.
    """
    if user is None or not channel_ids:
        return {}
    if user.role == "admin":
        return {cid: "admin" for cid in channel_ids}
    result = await session.execute(
        select(ChannelMember.channel_id, ChannelMember.role).where(
            ChannelMember.user_id == user.id,
            ChannelMember.channel_id.in_(channel_ids),
        )
    )
    return {cid: role for cid, role in result.all()}


def _level_for_row(
    channel: Channel, user: User | None, membership: dict[int, str]
) -> AccessLevel | None:
    """Mirror channel_access_level's decision without an extra DB call,
    given a pre-fetched membership map (from _batch_my_roles)."""
    role = membership.get(channel.id)
    if role is not None:
        return role  # type: ignore[return-value]
    if not channel.private:
        return "reader"
    return None


@router.get("", response_model=list[ChannelOut])
async def list_channels(
    session: SessionDep,
    user: Annotated[User | None, Depends(current_user_optional)],
) -> list[ChannelOut]:
    result = await session.execute(visible_channels_stmt(user))
    channels = list(result.scalars())
    membership = await _batch_my_roles(session, user, [c.id for c in channels])
    return [_channel_out(c, _level_for_row(c, user, membership)) for c in channels]


@router.post("", response_model=ChannelOut, status_code=status.HTTP_201_CREATED)
async def create_channel(
    payload: ChannelIn,
    session: SessionDep,
    admin: Annotated[User, Depends(require_admin)],
) -> ChannelOut:
    try:
        storage_prefix = normalize_prefix(payload.storage_prefix or payload.name)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    # Up to the commit, so that of two overlapping creates the second one
    # sees the first.
    async with storage_prefix_lock(session):
        existing = await session.execute(select(Channel).where(Channel.name == payload.name))
        if existing.scalar_one_or_none() is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="channel exists")
        try:
            await ensure_prefix_free(session, storage_prefix)
        except PrefixTaken as exc:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
        channel = Channel(
            name=payload.name,
            description=payload.description,
            private=payload.private,
            storage_prefix=storage_prefix,
            mirror_url=payload.mirror_url.rstrip("/") if payload.mirror_url else None,
            mirror_cache_seconds=payload.mirror_cache_seconds,
            mirror_retention_days=payload.mirror_retention_days if payload.mirror_url else None,
        )
        session.add(channel)
        await session.flush()
        # The creating admin is auto-enrolled as the channel's first owner so
        # non-server-admin users get a working management surface after
        # admin-driven channel creation. Server-admins bypass per-channel
        # rules anyway, but the row makes the ownership fact explicit.
        session.add(ChannelMember(channel_id=channel.id, user_id=admin.id, role="owner"))
        await audit.record(
            session,
            admin,
            "channel.create",
            channel_name=channel.name,
            meta={"private": channel.private, "mirror_url": channel.mirror_url},
        )
        await session.commit()
    await session.refresh(channel)
    return _channel_out(channel, my_role="admin")


@router.get("/{name}", response_model=ChannelOut)
async def get_channel(
    name: str,
    session: SessionDep,
    user: Annotated[User | None, Depends(current_user_optional)],
) -> ChannelOut:
    channel = await visible_channel_or_404(session, name, user)
    level = await channel_access_level(session, channel, user)
    return _channel_out(channel, my_role=level)


@router.patch("/{name}", response_model=ChannelOut)
async def update_channel(
    name: str,
    payload: ChannelPatch,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> ChannelOut:
    """Change how long a mirror channel keeps the packages it has fetched."""
    _ = name
    if not channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="only a mirror channel has a retention: its packages can be fetched again",
        )
    previous = channel.mirror_retention_days
    channel.mirror_retention_days = payload.mirror_retention_days
    await audit.record(
        session,
        user,
        "channel.update",
        channel_name=channel.name,
        meta={
            "from_mirror_retention_days": previous,
            "to_mirror_retention_days": payload.mirror_retention_days,
        },
    )
    await session.commit()
    await session.refresh(channel)
    return _channel_out(channel, my_role=await channel_access_level(session, channel, user))


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_channel(
    name: str,
    session: SessionDep,
    background: BackgroundTasks,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> None:
    _ = name  # consumed by the dep
    # Cascade via relationships — Package + PackageVersion + ChannelMember
    # rows all go. Blob cleanup runs in the background after the commit:
    # listing + deleting thousands of conda-forge mirror objects can take
    # minutes, and we don't want the HTTP response to hang on that. The
    # wipe is recorded in the same transaction: until it has finished, in
    # this process or a later one, no new channel can use the prefix.
    wipe = ChannelStorageWipe(channel_name=channel.name, storage_prefix=channel.storage_prefix)
    # The write lock lets an upload that is being published finish, so the
    # wipe finds what it stored; a later one sees that the channel is gone.
    # Always taken before the prefix lock, never while holding it.
    # The commit gives the connection back to the pool during the wait.
    await session.commit()
    async with channel_write_lock(session, channel.id), storage_prefix_lock(session):
        await session.delete(channel)
        session.add(wipe)
        await audit.record(session, user, "channel.delete", channel_name=wipe.channel_name)
        await session.commit()
    background.add_task(run_wipe, wipe.id)


@router.post("/{name}/reindex", status_code=status.HTTP_202_ACCEPTED)
async def trigger_reindex(
    name: str,
    background: BackgroundTasks,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_writer)],
    verify: bool = False,
) -> dict[str, str]:
    """Reconcile the channel's index with what is actually in storage.

    ``verify=true`` additionally re-hashes every archive rather than only
    those a routine pass already suspects. It reads the whole channel, so
    it is the deliberate repair for an index known to be wrong, not
    something to schedule.

    Mirror channels are rejected because their index is the upstream's.
    """
    _ = name
    if channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot reindex a mirror channel",
        )
    await audit.record(
        session,
        user,
        "channel.reindex",
        channel_name=channel.name,
        meta={"verify": verify},
    )
    await session.commit()
    background.add_task(_reindex_background, channel.name, verify)
    return {"status": "accepted", "channel": channel.name}


# --- member management --------------------------------------------------


@router.get("/{name}/members", response_model=list[MemberOut])
async def list_members(
    name: str,
    session: SessionDep,
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> list[MemberOut]:
    _ = name
    result = await session.execute(
        select(ChannelMember, User)
        .join(User, User.id == ChannelMember.user_id)
        .where(ChannelMember.channel_id == channel.id)
        .order_by(User.email)
    )
    return [
        MemberOut(
            user_id=member.user_id,
            email=user.email,
            username=user.username,
            role=member.role,
        )
        for member, user in result.all()
    ]


@router.post(
    "/{name}/members",
    response_model=MemberOut,
    status_code=status.HTTP_201_CREATED,
)
async def add_member(
    name: str,
    payload: MemberIn,
    session: SessionDep,
    actor: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> MemberOut:
    _ = name
    # Users must exist in our DB before they can be granted access. Pending
    # invitations (invite-by-email for someone who's never logged in) are
    # intentionally out of scope for the first cut.
    user_result = await session.execute(select(User).where(User.email == payload.email))
    target = user_result.scalar_one_or_none()
    if target is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="no user with that email — they need to log in at least once first",
        )
    existing = await session.execute(
        select(ChannelMember).where(
            ChannelMember.channel_id == channel.id,
            ChannelMember.user_id == target.id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="user is already a member — use PATCH to change their role",
        )
    member = ChannelMember(channel_id=channel.id, user_id=target.id, role=payload.role)
    session.add(member)
    await audit.record(
        session,
        actor,
        "member.add",
        channel_name=channel.name,
        target=target.email,
        meta={"role": payload.role, "user_id": target.id},
    )
    await session.commit()
    return MemberOut(
        user_id=target.id,
        email=target.email,
        username=target.username,
        role=payload.role,
    )


@router.patch("/{name}/members/{user_id}", response_model=MemberOut)
async def update_member(
    name: str,
    user_id: int,
    payload: MemberPatch,
    session: SessionDep,
    actor: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> MemberOut:
    _ = name
    member = await _get_member_or_404(session, channel.id, user_id)
    # Guard against orphaning a channel: don't let the last owner demote
    # themselves (or be demoted). Server admins can still rescue a channel
    # via the CLI regardless of membership.
    previous_role = member.role
    if member.role == "owner" and payload.role != "owner":
        await _assert_not_last_owner(session, channel.id)
    member.role = payload.role
    target_user = await session.get(User, member.user_id)
    await audit.record(
        session,
        actor,
        "member.update",
        channel_name=channel.name,
        target=target_user.email if target_user else None,
        meta={
            "user_id": member.user_id,
            "from_role": previous_role,
            "to_role": payload.role,
        },
    )
    await session.commit()
    return MemberOut(
        user_id=member.user_id,
        email=target_user.email if target_user else None,
        username=target_user.username if target_user else None,
        role=member.role,
    )


@router.delete("/{name}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    name: str,
    user_id: int,
    session: SessionDep,
    actor: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> None:
    _ = name
    member = await _get_member_or_404(session, channel.id, user_id)
    if member.role == "owner":
        await _assert_not_last_owner(session, channel.id)
    target_user = await session.get(User, member.user_id)
    await session.delete(member)
    await audit.record(
        session,
        actor,
        "member.remove",
        channel_name=channel.name,
        target=target_user.email if target_user else None,
        meta={"user_id": member.user_id, "role": member.role},
    )
    await session.commit()


async def _get_member_or_404(session, channel_id: int, user_id: int) -> ChannelMember:
    result = await session.execute(
        select(ChannelMember).where(
            ChannelMember.channel_id == channel_id,
            ChannelMember.user_id == user_id,
        )
    )
    member = result.scalar_one_or_none()
    if member is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="member not found")
    return member


async def _assert_not_last_owner(session, channel_id: int) -> None:
    """Raise 409 if the caller is about to remove the last owner of a channel.

    Called on both demote and delete paths. A channel without any owners
    is still reachable by server-admins via the CLI or the admin UI, but
    it becomes unmanageable through the normal API surface — better to
    reject than to orphan silently.
    """
    result = await session.execute(
        select(ChannelMember).where(
            ChannelMember.channel_id == channel_id,
            ChannelMember.role == "owner",
        )
    )
    owners = list(result.scalars())
    if len(owners) <= 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="cannot remove the last owner — promote another member first",
        )


# --- package upload / delete -------------------------------------------


@router.post(
    "/{name}/packages",
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra=multipart_openapi(
        "Body_upload_packages_api_channels__name__packages_post",
        {"files": {"type": "array", "items": FILE_SCHEMA, "title": "Files"}},
        required=["files"],
    ),
)
async def upload_packages(
    name: str,
    request: Request,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_writer)],
) -> dict[str, Any]:
    """Upload one or more .conda / .tar.bz2 archives into a channel.

    The server extracts each archive's ``info/index.json`` via rattler and
    uses the declared subdir to decide where to store it — the client
    doesn't pick. Requires writer+ access on the channel; mirror channels
    are rejected regardless (upstream is authoritative).

    **The response means the package is listed, not merely received.**
    repodata is updated before this returns, rather than from a task
    scheduled to run after it. Deferring that work makes the success
    reply a prediction: the artifact is in object storage and the index
    is not, so anything that stops the process in between — a crash, an
    eviction, a rollout — leaves a package that was accepted, is paid
    for, and can never be installed. Nothing in the reply distinguishes
    that from a publish that worked, which is what makes it worth
    ordering the writes rather than the acknowledgements.

    Partial success is allowed: individual file errors are reported in
    the ``results`` array while successfully-stored files still land.
    The response is always 202 as long as the request was well-formed.

    The body is read as it arrives, after the access checks, and access is
    checked again before anything is published. If the body breaks off or
    exceeds the limit, or access was withdrawn meanwhile, the archives not
    published yet are discarded.
    A large batch is published in groups, so earlier ones may be listed by
    then; the error says how many.
    """
    if channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot upload to a mirror channel",
        )
    upload_cfg = get_settings().upload
    body = UploadBody(request, max_total_bytes=upload_cfg.max_total_bytes)
    # Gives the connection back to the pool: the client decides how long the
    # body takes. The session takes one again to publish; ``user`` and
    # ``channel`` stay loaded, a commit doesn't expire them.
    await session.commit()

    storage = get_storage()
    results: list[dict[str, Any]] = []
    # Staged and not published yet, each with its entry in ``results``.
    pending: list[tuple[StagedPackage, dict[str, Any]]] = []
    running_total = 0

    def _failed(entry: dict[str, Any], exc: Exception) -> None:
        # ValueError and PackageExists are the caller's problem (a bad
        # archive, a name clash) and answered in the response; anything
        # else is ours.
        if not isinstance(exc, (ValueError, PackageExists)):
            report_exception(exc, kind="upload", where="package upload")
        entry["status"] = "error"
        entry["error"] = str(exc)

    async def _publish_pending() -> None:
        async def _record(_published: list[StagedPackage]) -> None:
            for item, entry in pending:
                if item.error is None:
                    entry.update(item.outcome())
                else:
                    _failed(entry, item.error)
            await record_uploads(session, user, channel, [entry for _, entry in pending])

        # The client decided how long the body took; access may be withdrawn.
        await recheck_channel_writer(request, name)
        await publish_staged(
            session, storage, channel, [item for item, _ in pending], before_commit=_record
        )
        pending.clear()

    try:
        async for part in body:
            if part.name != "files":
                continue
            if isinstance(part, FieldPart):
                raise not_a_file(part.value, "files", len(results))
            filename = part.filename.strip()
            entry: dict[str, Any] = {"filename": filename}
            results.append(entry)
            try:
                item = await stage_one_package(
                    part,
                    channel,
                    storage,
                    filename,
                    max_file_bytes=upload_cfg.max_file_bytes,
                    max_total_bytes=upload_cfg.max_total_bytes - running_total,
                )
            except HTTPException:
                raise  # The body itself is refused, not this file.
            except Exception as exc:
                _failed(entry, exc)
                continue
            running_total += item.package.size
            pending.append((item, entry))
            if sum(staged.memory for staged, _ in pending) >= MAX_STAGED_MEMORY:
                await _publish_pending()
        if not results:
            raise missing_file("files")
        if pending:
            await _publish_pending()
    except ChannelGone as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except HTTPException as exc:
        if published := sum(1 for r in results if r.get("status") == "stored"):
            exc.detail = f"{exc.detail}; {published} earlier file(s) are published"
        raise
    finally:
        for item, _ in pending:
            await item.staged.abort()

    log.info(
        "upload.batch",
        channel=channel.name,
        count=len(results),
        stored=sum(1 for r in results if r.get("status") == "stored"),
        replaced=sum(1 for r in results if r.get("replaced")),
        user=user.email,
    )
    return {"channel": channel.name, "results": results}


async def record_uploads(
    session: AsyncSession,
    user: User,
    channel: Channel,
    results: list[dict[str, Any]],
) -> None:
    """Add an audit row for every result that reached storage. Caller commits."""
    for r in results:
        if r.get("status") == "stored":
            await audit.record(
                session,
                user,
                "package.upload",
                channel_name=channel.name,
                target=r["filename"],
                meta={
                    "subdir": r.get("subdir"),
                    "size": r.get("size"),
                    "replaced": r.get("replaced"),
                },
            )


router.include_router(channel_imports.router)


@router.delete(
    "/{name}/packages/{subdir}/{filename}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_package(
    name: str,
    subdir: str,
    filename: str,
    session: SessionDep,
    background: BackgroundTasks,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_writer)],
) -> None:
    """Remove a single uploaded .conda / .tar.bz2 from a non-mirror channel.

    Deletes the bytes from object storage and the corresponding rows; if
    it was the last version of a package, the package row goes too. The
    record leaves repodata before this returns, so clients stop seeing
    the file at once; a background reindex then reconciles the rest.
    Requires writer+; mirror channels are rejected because upstream is
    authoritative.
    """
    _ = name
    if channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot delete from a mirror channel",
        )
    if subdir not in VALID_SUBDIRS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid subdir")
    if "/" in filename or ".." in filename or not filename.endswith((".conda", ".tar.bz2")):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="invalid filename")

    result = await session.execute(
        select(PackageVersion)
        .join(Package, Package.id == PackageVersion.package_id)
        .where(
            Package.channel_id == channel.id,
            PackageVersion.subdir == subdir,
            PackageVersion.filename == filename,
        )
    )
    version = result.scalar_one_or_none()
    if version is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="package version not found"
        )

    storage = get_storage()
    prefix = channel.storage_prefix.strip("/")
    key = f"{prefix}/{subdir}/{filename}"
    # Gives the connection back to the pool during the wait.
    await session.commit()
    async with channel_write_lock(session, channel.id):
        try:
            await require_channel(session, channel)
        except ChannelGone as exc:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
        # The record goes first: an index entry for a file that is gone
        # breaks installs, while a file nothing lists is harmless.
        await remove_records(storage, prefix, subdir, [filename])
        # Object already gone — keep going so the DB reaches a consistent state.
        with contextlib.suppress(FileNotFoundError):
            await storage.delete(key)

        package_id = version.package_id
        await session.delete(version)
        await session.flush()

        remaining = await session.execute(
            select(PackageVersion).where(PackageVersion.package_id == package_id).limit(1)
        )
        if remaining.scalar_one_or_none() is None:
            pkg = await session.get(Package, package_id)
            if pkg is not None:
                await session.delete(pkg)

        await audit.record(
            session,
            user,
            "package.delete",
            channel_name=channel.name,
            target=filename,
            meta={"subdir": subdir},
        )
        # Committed under the lock, so a reindex never sees the row this
        # delete has already unlisted.
        await session.commit()

    PACKAGE_DELETES.labels(channel=channel.name, subdir=subdir).inc()

    log.info(
        "upload.deleted",
        channel=channel.name,
        subdir=subdir,
        filename=filename,
        user=user.email,
    )
    background.add_task(_reindex_background, channel.name)


# --- about-metadata backfill -------------------------------------------

#: Rows one admin-triggered backfill run will open. The pass is
#: resumable, so this is a bound on a single click rather than on the
#: total work: when a run stops here the response says so and the
#: operator can start another. It exists because each row means pulling
#: a package archive out of object storage, and an unbounded click on a
#: large channel is an unpleasant surprise on metered egress.
_BACKFILL_JOB_LIMIT = 1000

#: Strong refs to in-flight backfill runners, for the same reason as
#: ``_RUNNING_IMPORTS``: asyncio.create_task only holds a weak ref, and
#: a task nothing strong-refs can be collected mid-run.
_RUNNING_BACKFILLS: set[asyncio.Task[None]] = set()

_BACKFILL_KIND = "about_backfill"


class MaintenanceJobOut(BaseModel):
    id: int
    kind: str
    channel: str | None
    status: str
    total_count: int
    completed_count: int
    failed_count: int
    with_metadata_count: int
    current_target: str | None
    error: str | None
    created_at: datetime
    finished_at: datetime | None


def _maintenance_job_out(job: MaintenanceJob, channel_name: str | None) -> MaintenanceJobOut:
    return MaintenanceJobOut(
        id=job.id,
        kind=job.kind,
        channel=channel_name,
        status=job.status,
        total_count=job.total_count,
        completed_count=job.completed_count,
        failed_count=job.failed_count,
        with_metadata_count=job.with_metadata_count,
        current_target=job.current_target,
        error=job.error,
        created_at=job.created_at,
        finished_at=job.finished_at,
    )


@router.post("/{name}/backfill-about", status_code=status.HTTP_202_ACCEPTED)
async def trigger_about_backfill(
    name: str,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> dict[str, Any]:
    """Start a pass that reads package metadata from stored archives.

    Versions indexed before the server captured ``info/about.json`` have
    no docs link, homepage or summary, and a reindex will not give them
    one — it only opens archives for versions that were added or
    changed. This is the deliberate pass over the rest.

    Returns immediately with a job id; the work runs in the background
    and the job row carries progress. Safe to run repeatedly: versions
    already inspected are skipped, so a second run only picks up what
    the first did not reach.
    """
    _ = name
    if channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="mirror channels have no stored versions to backfill",
        )

    # One at a time per channel. Two concurrent passes would select
    # overlapping rows and download the same archives twice — correct,
    # thanks to the stamp, but paid for twice.
    running = await session.scalar(
        select(func.count(MaintenanceJob.id)).where(
            MaintenanceJob.channel_id == channel.id,
            MaintenanceJob.kind == _BACKFILL_KIND,
            MaintenanceJob.status.in_(["pending", "running"]),
        )
    )
    if running:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="a metadata backfill is already running for this channel",
        )

    pending = await count_pending(session, channel)
    if not pending:
        return {
            "status": "up-to-date",
            "channel": channel.name,
            "pending": 0,
            "job_id": None,
        }

    job = MaintenanceJob(
        kind=_BACKFILL_KIND,
        channel_id=channel.id,
        user_id=user.id,
        status="pending",
        total_count=min(pending, _BACKFILL_JOB_LIMIT),
    )
    session.add(job)
    await audit.record(
        session,
        user,
        "channel.backfill_about",
        channel_name=channel.name,
        meta={"pending": pending, "limit": _BACKFILL_JOB_LIMIT},
    )
    await session.commit()
    await session.refresh(job)

    task = asyncio.create_task(
        _run_about_backfill(job_id=job.id, channel_id=channel.id, channel_name=channel.name)
    )
    _RUNNING_BACKFILLS.add(task)
    task.add_done_callback(_RUNNING_BACKFILLS.discard)

    log.info(
        "about.backfill_enqueued",
        job_id=job.id,
        channel=channel.name,
        pending=pending,
        user=user.email,
    )
    return {
        "status": "accepted",
        "job_id": job.id,
        "channel": channel.name,
        "pending": pending,
        "status_url": f"/api/channels/{channel.name}/backfill-about/jobs/{job.id}",
    }


@router.get(
    "/{name}/backfill-about/jobs/{job_id}",
    response_model=MaintenanceJobOut,
)
async def get_about_backfill_job(
    name: str,
    job_id: int,
    session: SessionDep,
    channel: Annotated[Channel, Depends(require_channel_owner)],
) -> MaintenanceJobOut:
    """Progress + outcome for a backfill job. Polled by the UI."""
    _ = name
    result = await session.execute(
        select(MaintenanceJob).where(
            MaintenanceJob.id == job_id,
            MaintenanceJob.channel_id == channel.id,
            MaintenanceJob.kind == _BACKFILL_KIND,
        )
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="backfill job not found",
        )
    return _maintenance_job_out(job, channel.name)


async def _run_about_backfill(*, job_id: int, channel_id: int, channel_name: str) -> None:
    """Background runner for one admin-triggered backfill.

    Owns its own sessions — the request that created the job is long
    gone. The batch runner commits the version rows as it goes, and this
    mirrors those commits onto the job row so the UI's poll shows real
    progress rather than jumping from 0 to done.
    """
    sm = get_sessionmaker()
    storage = get_storage()

    async with sm() as session:
        job = await _live_job(session, MaintenanceJob, job_id, channel_name)
        if job is None:
            log.warning("about.backfill_job_missing", job_id=job_id)
            return
        job.status = "running"
        await session.commit()

    try:
        async with sm() as session:
            channel = await session.get(Channel, channel_id)
            if channel is None or channel.name != channel_name:
                raise ChannelGone(f"channel {channel_name!r} was deleted")

            async def _on_progress(stats: BackfillStats) -> None:
                # Separate session: the batch runner owns `session` and
                # is mid-transaction on the version rows.
                async with sm() as progress_session:
                    j = await _live_job(progress_session, MaintenanceJob, job_id, channel_name)
                    if j is None:
                        return
                    j.completed_count = stats.inspected
                    j.failed_count = stats.failed
                    j.with_metadata_count = stats.with_metadata
                    await progress_session.commit()

            stats = await backfill_about_batch(
                session,
                storage,
                channel,
                limit=_BACKFILL_JOB_LIMIT,
                concurrency=DEFAULT_CONCURRENCY,
                on_progress=_on_progress,
            )

        async with sm() as session:
            j = await _live_job(session, MaintenanceJob, job_id, channel_name)
            if j is not None:
                j.status = "completed"
                j.completed_count = stats.inspected
                j.failed_count = stats.failed
                j.with_metadata_count = stats.with_metadata
                j.total_count = stats.touched
                # Not an error — the run hit its own bound. Surfacing it
                # here is how the operator learns to click again.
                if stats.hit_limit:
                    j.error = "stopped at this run's limit; run again to continue"
                j.finished_at = _dt.datetime.now(_dt.UTC)
                await session.commit()

        log.info(
            "about.backfill_completed",
            job_id=job_id,
            channel=channel_name,
            inspected=stats.inspected,
            with_metadata=stats.with_metadata,
            failed=stats.failed,
        )
    except Exception as exc:
        if await channel_is_gone(channel_name):
            log.info("about.backfill_channel_deleted", job_id=job_id, channel=channel_name)
            return
        report_exception(exc, kind="job", where="about backfill")
        log.exception("about.backfill_failed", job_id=job_id, channel=channel_name)
        async with sm() as session:
            j = await _live_job(session, MaintenanceJob, job_id, channel_name)
            if j is not None:
                j.status = "failed"
                j.error = error_text(exc)
                j.finished_at = _dt.datetime.now(_dt.UTC)
                await session.commit()


async def _reindex_background(channel_name: str, verify: bool = False) -> None:
    """Run a reindex in its own session so the request's session isn't held open.

    For BackgroundTasks only: nothing is left to report a failure to once
    the response has gone, so it is logged (and counted by run_reindex).
    """
    try:
        await run_reindex_by_name(channel_name, get_storage(), verify=verify)
    except MirrorChannel as exc:
        # Deleted and created again as a mirror since this was queued.
        log.warning("reindex.refused", channel=channel_name, error=str(exc))
    except Exception as exc:
        report_exception(exc, kind="reindex", where="reindex")
        log.exception("reindex.failed", channel=channel_name, error=str(exc))
