from __future__ import annotations

import secrets

from starlette.responses import JSONResponse


class HealthCheckMiddleware:
    """Unauthenticated liveness endpoint for HTTP deployments."""

    def __init__(self, app, path: str = "/healthz") -> None:
        self.app = app
        self.path = path

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope.get("path") == self.path:
            await JSONResponse({"ok": True, "service": "caddy-mcp"})(scope, receive, send)
            return
        await self.app(scope, receive, send)


class BearerTokenAuthMiddleware:
    """Require a static bearer token on HTTP transports."""

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode("utf-8")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            if not secrets.compare_digest(headers.get(b"authorization", b""), self.expected):
                response = JSONResponse(
                    {"error": "unauthorized", "detail": "Missing or invalid bearer token"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
