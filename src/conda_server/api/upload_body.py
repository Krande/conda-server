"""Read a multipart upload as it arrives, one part at a time.

A route that declares ``UploadFile`` gets it only after the framework wrote
the whole body to temporary files, and it does so before it resolves any
dependency: before the caller is known, and without a limit on the size. The
upload routes therefore take the bare request, check it, and read the body
here. Nothing is written to disk: whoever consumes a :class:`FilePart` decides
where its bytes go, and until it reads on, the client has to wait.

Refusals are the answers the framework gives for the same request.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

from fastapi import HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import MultipartParser, parse_options_header
from starlette.datastructures import Headers
from starlette.requests import ClientDisconnect

#: The framework's own limits, kept.
MAX_FILES = 1000
MAX_FIELDS = 1000
MAX_FIELD_BYTES = 1024 * 1024

#: Names and values of one part's headers together.
MAX_PART_HEADER_BYTES = 16 * 1024

#: What a body may have on top of its files: boundaries, part headers and
#: form fields. The files themselves are counted exactly.
FRAMING_ALLOWANCE = 2 * 1024 * 1024

#: The start of a ``filename*`` parameter. Inside a quoted value it may match
#: too, but what is read there never becomes a parameter.
_EXTENDED_FILENAME = re.compile(rb"(;[ \t]*)filename\*[ \t]*=", re.IGNORECASE)


@dataclass
class FieldPart:
    """A form field without a file name, complete."""

    name: str
    value: str


@dataclass(eq=False)
class FilePart:
    """A file whose bytes are still arriving. Read it before the next part."""

    name: str
    filename: str
    headers: Headers
    _body: UploadBody
    _done: bool = False

    async def read(self, size: int = -1) -> bytes:
        """The next bytes, at most ``size``; ``b""`` once the file is complete.

        A body that breaks off raises, so ``b""`` is never a truncated file.
        """
        if self._done or size == 0:
            return b""
        data = await self._body._next_event()
        if not isinstance(data, bytes):
            self._done = True
            return b""
        if 0 < size < len(data):
            self._body._events.appendleft(data[size:])
            data = data[:size]
        return data


@dataclass
class _PartHead:
    """The part being parsed, until its headers are complete."""

    size: int = 0
    name: bytes = b""
    value: bytes = b""
    headers: list[tuple[bytes, bytes]] = field(default_factory=list)


class _FileEnd:
    """Marks the end of a file between its last bytes and the next part."""


class UploadBody:
    """The parts of a request's multipart body: ``async for part in body``.

    What is left of a file when the next part is asked for is read and
    dropped, so a refused file costs no disk and the ones after it still
    count. Raises ``HTTPException``: 413 above ``max_total_bytes``, right
    here if the Content-Length already says so, and 400 for a body that is
    malformed or ends early.
    """

    def __init__(self, request: Request, *, max_total_bytes: int) -> None:
        self._max_total_bytes = max_total_bytes
        self._max_body_bytes = max_total_bytes + FRAMING_ALLOWANCE
        declared = request.headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > self._max_body_bytes:
            raise self._too_large()

        self._stream = request.stream()
        self._events: deque[FieldPart | FilePart | bytes | _FileEnd] = deque()
        self._body_bytes = 0
        self._file_bytes = 0
        self._files = 0
        self._fields = 0
        self._complete = False
        self._head = _PartHead()
        # The part whose data is being parsed: a file, or a field's name and value.
        self._in_file = False
        self._field_name = ""
        self._field_value = bytearray()

        self._parser: MultipartParser | None = None
        content_type, params = parse_options_header(request.headers.get("content-type"))
        if content_type != b"multipart/form-data":
            return  # No parts, and so no file: the route says that is missing.
        if not params.get(b"boundary"):
            raise _malformed("Missing boundary in multipart.")
        self._charset = params.get(b"charset", b"utf-8").decode("latin-1")
        self._parser = MultipartParser(
            params[b"boundary"],
            {
                "on_part_begin": self._on_part_begin,
                "on_header_field": self._on_header_field,
                "on_header_value": self._on_header_value,
                "on_header_end": self._on_header_end,
                "on_headers_finished": self._on_headers_finished,
                "on_part_data": self._on_part_data,
                "on_part_end": self._on_part_end,
                "on_end": self._on_end,
            },
            # The parser's own limit is lower than MAX_PART_HEADER_BYTES and
            # would refuse first; _count_header applies ours.
            max_header_size=self._max_body_bytes,
        )

    def __aiter__(self) -> UploadBody:
        return self

    async def __anext__(self) -> FieldPart | FilePart:
        while (event := await self._next_event()) is not None:
            if isinstance(event, FieldPart | FilePart):
                return event
        raise StopAsyncIteration

    async def _next_event(self) -> FieldPart | FilePart | bytes | _FileEnd | None:
        """What the parser found next; ``None`` after a complete body."""
        if self._parser is None:
            return None
        while not self._events:
            try:
                chunk = await anext(self._stream, None)
            except ClientDisconnect as exc:
                # Nobody is there to read the answer, but it ends the request
                # as the client's failure and not as one of the server.
                raise _malformed() from exc
            if chunk is None:
                if self._body_bytes and not self._complete:
                    raise _malformed()
                return None
            self._body_bytes += len(chunk)
            if self._body_bytes > self._max_body_bytes:
                raise self._too_large()
            try:
                self._parser.write(chunk)
            except FormParserError as exc:
                raise _malformed() from exc
        return self._events.popleft()

    def _too_large(self) -> HTTPException:
        return HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=(
                f"request exceeds {self._max_total_bytes // (1024 * 1024)} MiB "
                f"aggregate upload limit"
            ),
        )

    # Parser callbacks. They run inside one write(), so what they queue is
    # bounded by the size of the chunk.

    def _on_part_begin(self) -> None:
        self._head = _PartHead()

    def _count_header(self, size: int) -> None:
        self._head.size += size
        if self._head.size > MAX_PART_HEADER_BYTES:
            raise _malformed(
                f"Part headers exceeded maximum size of {MAX_PART_HEADER_BYTES // 1024}KB."
            )

    def _on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._head.name += data[start:end]

    def _on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_header(end - start)
        self._head.value += data[start:end]

    def _on_header_end(self) -> None:
        head = self._head
        head.headers.append((head.name.lower(), head.value))
        head.name = head.value = b""

    def _on_headers_finished(self) -> None:
        disposition = dict(self._head.headers).get(b"content-disposition")
        _, options = parse_options_header(disposition)
        if b"name" not in options:
            raise _malformed('The Content-Disposition header field "name" must be provided.')
        name = self._decode(options[b"name"])
        filename = _extended_filename(disposition)
        if filename is None and b"filename" in options:
            filename = self._decode(options[b"filename"])
        self._in_file = filename is not None
        if filename is not None:
            self._files += 1
            if self._files > MAX_FILES:
                raise _malformed(f"Too many files. Maximum number of files is {MAX_FILES}.")
            headers = Headers(raw=self._head.headers)
            self._events.append(FilePart(name, filename, headers, self))
        else:
            self._fields += 1
            if self._fields > MAX_FIELDS:
                raise _malformed(f"Too many fields. Maximum number of fields is {MAX_FIELDS}.")
            self._field_name = name
            self._field_value = bytearray()

    def _on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._in_file:
            self._file_bytes += end - start
            if self._file_bytes > self._max_total_bytes:
                raise self._too_large()
            self._events.append(data[start:end])
        else:
            if len(self._field_value) + end - start > MAX_FIELD_BYTES:
                raise _malformed(f"Part exceeded maximum size of {MAX_FIELD_BYTES // 1024}KB.")
            self._field_value += data[start:end]

    def _on_part_end(self) -> None:
        if self._in_file:
            self._events.append(_FileEnd())
        else:
            self._events.append(FieldPart(self._field_name, self._decode(self._field_value)))

    def _on_end(self) -> None:
        self._complete = True

    def _decode(self, raw: bytes | bytearray) -> str:
        try:
            return raw.decode(self._charset)
        except (UnicodeDecodeError, LookupError):
            return raw.decode("latin-1")


def _extended_filename(disposition: bytes | None) -> str | None:
    """The value of a part's ``filename*`` (RFC 5987), ``None`` without a readable one.

    It counts before a plain ``filename``, whatever their order. The parser
    ignores such parameters, but returns the value under another name.
    """
    renamed, count = _EXTENDED_FILENAME.subn(rb"\1filename-ext=", disposition or b"")
    if not count:
        return None
    _, options = parse_options_header(renamed)
    charset, quote, rest = options.get(b"filename-ext", b"").decode("latin-1").partition("'")
    _, second_quote, value = rest.partition("'")
    if not (quote and second_quote):
        return None
    try:
        return unquote(value, encoding=charset or "utf-8", errors="replace")
    except LookupError:
        return unquote(value, encoding="latin-1")


def _malformed(detail: str = "There was an error parsing the body") -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def missing_file(name: str) -> RequestValidationError:
    """The 422 for a body without the file field ``name``."""
    return RequestValidationError(
        [{"type": "missing", "loc": ("body", name), "msg": "Field required", "input": None}]
    )


def not_a_file(value: str, *loc: str | int) -> RequestValidationError:
    """The 422 for a text field where a file belongs."""
    return RequestValidationError(
        [
            {
                "type": "value_error",
                "loc": ("body", *loc),
                "msg": "Value error, Expected UploadFile, received: <class 'str'>",
                "input": value,
                "ctx": {"error": {}},
            }
        ]
    )


def not_a_string(part: FilePart) -> RequestValidationError:
    """The 422 for a file where a text field belongs."""
    return RequestValidationError(
        [
            {
                "type": "string_type",
                "loc": ("body", part.name),
                "msg": "Input should be a valid string",
                "input": {"filename": part.filename},
            }
        ]
    )


def multipart_openapi(
    title: str, properties: dict[str, Any], *, required: list[str]
) -> dict[str, Any]:
    """``openapi_extra`` for a route that reads its body with :class:`UploadBody`."""
    schema = {"type": "object", "title": title, "properties": properties, "required": required}
    return {
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": schema}},
        }
    }


#: Schema of a file in a multipart body.
FILE_SCHEMA = {"type": "string", "contentMediaType": "application/octet-stream"}
