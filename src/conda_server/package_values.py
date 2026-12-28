"""Which values of a package its database row can hold.

Postgres refuses a value that does not fit its column and SQLite stores it.
A package's archive and index are written before its row, so a value that
only the database refuses leaves a package that is listed, has no row, and
makes every later reindex of its channel fail. The values that identify a
package are therefore checked here before anything is written, the same for
every database. The limits are read from the columns.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger
from sqlalchemy.orm import InstrumentedAttribute

from conda_server.models import Package, PackageVersion


def text_limit(column: InstrumentedAttribute[Any]) -> int:
    """How many characters a text column of a model holds."""
    length = getattr(column.type, "length", None)
    assert isinstance(length, int), f"{column} has no length"
    return length


def check_package_values(name: str, index: Any, filename: str) -> None:
    """Raise ``ValueError`` unless a row can hold what identifies the package.

    ``index`` is the archive's ``rattler.IndexJson``.
    """
    check_package_name(name)
    _check_text("version", str(index.version), PackageVersion.version)
    _check_text("build", str(index.build), PackageVersion.build)
    _check_text("file name", filename, PackageVersion.filename)

    bits = 64 if isinstance(PackageVersion.build_number.type, BigInteger) else 32
    largest = 2 ** (bits - 1) - 1
    if not 0 <= int(index.build_number or 0) <= largest:
        raise ValueError(f"build number is not between 0 and {largest}")

    try:
        # Converted on access, and that fails outside the range of a datetime.
        # Both databases hold everything inside it.
        _ = index.timestamp
    except (ValueError, OverflowError, OSError) as exc:
        raise ValueError("timestamp is not between the years 1 and 9999") from exc


def check_package_name(name: str) -> None:
    """Raise ``ValueError`` unless a row can hold the package name."""
    _check_text("package name", name, Package.name)


def _check_text(field: str, value: str, column: InstrumentedAttribute[str]) -> None:
    if len(value) > (limit := text_limit(column)):
        raise ValueError(f"{field} is longer than {limit} characters")
    if "\x00" in value:
        raise ValueError(f"{field} contains a NUL character")
