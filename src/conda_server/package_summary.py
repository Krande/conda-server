"""The packages of a channel in one line each, for the channel page.

Says what the full package list would, by the same order: the version of a
package's first file, the platforms in the order its files name them, and the
number of files. Only the first file of each platform decides any of that, so
the files are read in parts and the others forgotten at once. The memory this
takes grows with the packages, not with their versions, and other requests get
their turn between two parts.
"""

from __future__ import annotations

from typing import NamedTuple

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conda_server.mirror_listing import cached_files
from conda_server.models import Channel, Package, PackageVersion
from conda_server.storage import Storage
from conda_server.versions import Artifact, compare_artifacts, sort_versions

#: Rows taken from the database at a time.
_ROWS_PER_PART = 1000


class PackageSummary(BaseModel):
    name: str
    latest_version: str | None = Field(
        description="Newest version in conda's order; null for a package without versions."
    )
    subdirs: list[str] = Field(
        description="Platforms with a file of the package, the one with the newest file first."
    )
    version_count: int = Field(
        description="Number of files: each build on each platform counts as one."
    )


class _File(NamedTuple):
    """What decides a file's place. Much faster to read than a database row."""

    version: str
    build: str
    build_number: int
    subdir: str


class _Summarizer:
    """Takes the files of one package in any order."""

    def __init__(self) -> None:
        self._count = 0
        self._first: dict[str, tuple[int, Artifact]] = {}

    def add(self, position: int, artifact: Artifact) -> None:
        """``position`` decides between files that are equal in conda's order."""
        self._count += 1
        first = self._first.get(artifact.subdir)
        if first is not None:
            order = compare_artifacts(artifact, first[1]) or position - first[0]
            if order > 0:
                return
        self._first[artifact.subdir] = (position, artifact)

    def summary(self, name: str) -> PackageSummary:
        ordered = sort_versions(artifact for _, artifact in self._first.values())
        return PackageSummary(
            name=name,
            latest_version=ordered[0].version if ordered else None,
            subdirs=[artifact.subdir for artifact in ordered],
            version_count=self._count,
        )


async def summarize_rows(session: AsyncSession, channel: Channel) -> list[PackageSummary]:
    """The packages in the database, ordered by name as the database orders them."""
    result = await session.execute(
        select(Package.id, Package.name)
        .where(Package.channel_id == channel.id)
        .order_by(Package.name)
    )
    names = result.all()
    packages = {row.id: _Summarizer() for row in names}

    versions = await session.stream(
        select(
            PackageVersion.package_id,
            PackageVersion.id,
            PackageVersion.version,
            PackageVersion.build,
            PackageVersion.build_number,
            PackageVersion.subdir,
        )
        .join(Package, Package.id == PackageVersion.package_id)
        .where(Package.channel_id == channel.id)
        .execution_options(yield_per=_ROWS_PER_PART)
    )
    async for part in versions.partitions():
        for package_id, version_id, *columns in part:
            # A package added since the names were read is not in there.
            if package := packages.get(package_id):
                package.add(version_id, _File(*columns))
    return [packages[row.id].summary(row.name) for row in names]


async def summarize_mirror(storage: Storage, channel: Channel) -> list[PackageSummary]:
    """The packages a mirror has cached, which only its storage knows."""
    packages: dict[str, _Summarizer] = {}
    position = 0
    async for file in cached_files(storage, channel):
        position += 1
        packages.setdefault(file.name, _Summarizer()).add(position, file)
    return [packages[name].summary(name) for name in sorted(packages)]
