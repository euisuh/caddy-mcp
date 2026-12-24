from __future__ import annotations

import secrets

from starlette.datastructures import Headers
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
        self.expected = token.encode("utf-8")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            scheme, _, supplied = headers.get(b"authorization", b"").partition(b" ")
            if scheme.lower() != b"bearer" or not secrets.compare_digest(supplied, self.expected):
                response = JSONResponse(
                    {"error": "unauthorized", "detail": "Missing or invalid bearer token"},
                    status_code=401,
                    headers={"WWW-Authenticate": "Bearer"},
                )
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


class AllowedHostsMiddleware:
    """Check HTTP Host and Origin before handling MCP requests."""

    def __init__(self, app, hosts: set[str]) -> None:
        self.app = app
        self.hosts = hosts
        self.origins = {f"{scheme}://{host}" for scheme in ("http", "https") for host in hosts}
        for host in hosts:
            for scheme, port in (("http", ":80"), ("https", ":443")):
                if host.endswith(port):
                    self.origins.add(f"{scheme}://{host.removesuffix(port)}")

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            headers = Headers(scope=scope)
            hosts = headers.getlist("host")
            origins = headers.getlist("origin")
            if (len(hosts) != 1 or hosts[0].lower() not in self.hosts
                    or len(origins) > 1 or (origins and origins[0].lower() not in self.origins)):
                await JSONResponse({"error": "Invalid Host or Origin"}, status_code=403)(scope, receive, send)
                return
        await self.app(scope, receive, send)
