"""Report unhandled exceptions in request handling.

A plain ASGI middleware rather than an exception handler: it sees the
exception, hands it to the reporter, and re-raises, so the response
(Starlette's 500) and the server's own logging are exactly what they
were without it.
"""

from __future__ import annotations

from starlette.types import ASGIApp, Receive, Scope, Send

from conda_server.issue_report.reporter import report_exception


def route_of(scope: Scope) -> str:
    """``METHOD /route/{template}``: never the raw path, which carries
    channel and package names."""
    method = scope.get("method", "")
    route = scope.get("route")
    path = getattr(route, "path", None)
    if path:
        return f"{method} {path}".strip()
    endpoint = scope.get("endpoint")
    name = getattr(endpoint, "__qualname__", None) or getattr(endpoint, "__name__", None)
    return f"{method} {name}".strip() if name else f"{method} <unrouted>".strip()


class FailureReportMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        except Exception as exc:
            report_exception(exc, kind="request", where=route_of(scope))
            raise
