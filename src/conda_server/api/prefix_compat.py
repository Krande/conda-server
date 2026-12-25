"""Upload endpoint speaking the prefix.dev protocol, for ``rattler-build publish``.

rattler-build (and ``rattler-build upload prefix``) picks its upload backend
from the ``--to`` URL. ``prefix://<host>/<channel>`` selects the prefix.dev
backend for any host, which sends:

    POST https://<host>/api/v1/upload/<channel>[?force=true]
    Authorization: Bearer <token>
    multipart/form-data: part "file" (the archive, with X-File-Name and
    X-File-SHA256 part headers), optionally part "attestation"

and reads the status code only: 2xx is success, 409 means "already there"
(which ``--skip-existing`` turns into a warning), 401/403/413/422 are
reported as-is, 5xx is retried.

This is a thin shim over the native upload path, so storage, indexing,
limits and audit behave identically. The one deliberate difference is
overwrite semantics: the native endpoint replaces an existing archive,
while this one follows prefix.dev and refuses unless ``force=true``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, status

from conda_server.api.channels import record_uploads
from conda_server.api.upload_body import (
    FILE_SCHEMA,
    FieldPart,
    FilePart,
    UploadBody,
    missing_file,
    multipart_openapi,
    not_a_file,
    not_a_string,
)
from conda_server.auth import current_user, recheck_channel_writer, require_channel_writer
from conda_server.config import get_settings
from conda_server.db import SessionDep
from conda_server.logging import get_logger
from conda_server.models import Channel, User
from conda_server.publish import (
    ChannelGone,
    PackageExists,
    StagedPackage,
    publish_staged,
    stage_one_package,
)
from conda_server.storage import get_storage

router = APIRouter(prefix="/api/v1", tags=["compat"])
log = get_logger(__name__)


@router.post(
    "/upload/{name}",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=multipart_openapi(
        "Body_prefix_upload_api_v1_upload__name__post",
        {
            "file": {**FILE_SCHEMA, "title": "File"},
            "attestation": {
                "anyOf": [{"type": "string"}, {"type": "null"}],
                "title": "Attestation",
            },
        },
        required=["file"],
    ),
)
async def prefix_upload(
    name: str,
    request: Request,
    session: SessionDep,
    user: Annotated[User, Depends(current_user)],
    channel: Annotated[Channel, Depends(require_channel_writer)],
    force: bool = False,
) -> dict[str, Any]:
    """Upload one archive the way rattler-build's prefix backend sends it.

    The attestation part is accepted so clients that send one don't fail,
    but it is not stored — there is nowhere to serve it from yet.
    """
    if channel.mirror_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="cannot upload to a mirror channel",
        )

    upload_cfg = get_settings().upload
    storage = get_storage()
    body = UploadBody(request, max_total_bytes=upload_cfg.max_total_bytes)
    # Gives the connection back to the pool while the body arrives, as in
    # the native route.
    await session.commit()

    entry: dict[str, Any] = {}
    item: StagedPackage | None = None
    refusal: Exception = missing_file("file")

    async def _record(published: list[StagedPackage]) -> None:
        for stored in published:
            entry.update(stored.outcome())
            await record_uploads(session, user, channel, [entry])

    try:
        async for part in body:
            if part.name == "attestation" and isinstance(part, FilePart):
                raise not_a_string(part)
            if part.name != "file":
                continue
            # Of a repeated field the last one counts.
            if item is not None:
                await item.staged.abort()
                item = None
            if isinstance(part, FieldPart):
                refusal = not_a_file(part.value, "file")
                continue
            # The client names the file both in the part's filename and in a
            # part header; prefer the header since that is the one it hashes
            # against.
            filename = (part.headers.get("x-file-name") or part.filename).strip()
            entry["filename"] = filename
            try:
                item = await stage_one_package(
                    part,
                    channel,
                    storage,
                    filename,
                    max_file_bytes=upload_cfg.max_file_bytes,
                    max_total_bytes=upload_cfg.max_total_bytes,
                    replace=force,
                    expected_sha256=part.headers.get("x-file-sha256"),
                )
            except (PackageExists, ValueError) as exc:
                refusal = _refusal(exc)
        if item is None:
            raise refusal
        # The client decided how long the body took; access may be withdrawn.
        await recheck_channel_writer(request, name)
        await publish_staged(session, storage, channel, [item], before_commit=_record)
    except ChannelGone as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    finally:
        if item is not None:
            await item.staged.abort()
    if isinstance(item.error, (PackageExists, ValueError)):
        raise _refusal(item.error) from item.error
    if item.error is not None:
        raise item.error

    log.info(
        "upload.prefix_compat",
        channel=channel.name,
        filename=entry["filename"],
        replaced=entry.get("replaced"),
        user=user.email,
    )
    return {"channel": channel.name, **entry}


def _refusal(exc: PackageExists | ValueError) -> HTTPException:
    """The answer to an upload that is refused for what it contains."""
    code = (
        status.HTTP_409_CONFLICT
        if isinstance(exc, PackageExists)
        else status.HTTP_422_UNPROCESSABLE_ENTITY
    )
    return HTTPException(status_code=code, detail=str(exc))
