"""Keep shared caches from storing answers that depend on who asks.

A shared cache in front of the server may store an answer marked
``public``, or one without a Cache-Control, and hand it to another caller.
A plain ASGI middleware sees every answer of a route, whichever branch
returned it and errors included, and leaves the body alone.
"""

from __future__ import annotations

from fastapi import Request
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


def mark_private(request: Request) -> None:
    """Make the answer to this request ``private``, whatever the route sets.

    Call it only once the caller is known to see the channel: on the 404
    for a hidden channel the header would tell it from a missing one.
    """
    request.state.private_answer = True


def _as_private(value: str) -> str:
    directives = [d.strip() for d in value.split(",") if d.strip()]
    shared = ("public", "private", "s-maxage")
    kept = [d for d in directives if d.split("=", 1)[0].lower() not in shared]
    return ", ".join(["private", *kept])


class CacheControlMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_marked(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                # The route's template, not the raw path: "api" is also a
                # valid channel name.
                route = getattr(scope.get("route"), "path", "")
                if scope.get("state", {}).get("private_answer"):
                    headers["Cache-Control"] = _as_private(headers.get("Cache-Control", ""))
                elif route.startswith("/api/"):
                    headers.setdefault("Cache-Control", "private")
            await send(message)

        await self.app(scope, receive, send_marked)
