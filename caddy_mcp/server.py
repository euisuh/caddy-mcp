from __future__ import annotations

import os
from contextlib import asynccontextmanager
from ipaddress import ip_address
from typing import Any

from fastmcp import FastMCP
from starlette.middleware import Middleware

from caddy_mcp.auth import BearerTokenAuthMiddleware, HealthCheckMiddleware
from caddy_mcp.caddyfile import adapt_caddyfile, local_validation_enabled, validate_caddyfile
from caddy_mcp.client import CaddyAdminClient, CaddyAPIError, ConfigMethod


def _read_only() -> bool:
    return os.environ.get("CADDY_READ_ONLY", "").strip().lower() in {"1", "true", "yes"}


def get_sse_middleware() -> list[Middleware]:
    middleware = [Middleware(HealthCheckMiddleware)]
    token = os.environ.get("MCP_BEARER_TOKEN")
    if token:
        middleware.append(Middleware(BearerTokenAuthMiddleware, token=token))
    return middleware


def build_server() -> FastMCP:
    client = CaddyAdminClient(os.environ.get("CADDY_ADMIN_URL"))

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield
        finally:
            client.close()

    mcp = FastMCP("caddy-mcp", lifespan=lifespan)

    @mcp.tool
    def get_config(path: str = "") -> Any:
        """Read Caddy's active JSON config, optionally below /config/{path}."""
        return client.get_config(path)

    @mcp.tool
    def list_reverse_proxy_upstreams() -> list[dict[str, Any]]:
        """Summarize host matchers and reverse_proxy upstreams from the active config."""
        return client.reverse_proxy_upstreams()

    @mcp.tool
    def get_upstream_health() -> list[dict[str, Any]]:
        """Live reverse_proxy upstream status (address, in-flight requests, failures) via GET /reverse_proxy/upstreams."""
        return client.upstream_health()

    @mcp.resource("caddy://config")
    def config_resource() -> dict[str, Any]:
        return client.get_config()

    @mcp.resource("caddy://upstreams")
    def upstreams_resource() -> list[dict[str, Any]]:
        return client.upstream_health()

    @mcp.tool
    def doctor() -> dict[str, Any]:
        """Check admin connectivity, configured proxy routes, and recorded upstream failures."""
        try:
            routes = client.reverse_proxy_upstreams()
        except CaddyAPIError as exc:
            return {"ok": False, "error": str(exc)}
        try:
            health = client.upstream_health()
        except CaddyAPIError as exc:
            return {"ok": False, "routes": routes, "error": str(exc)}
        failures = [upstream for upstream in health if upstream.get("fails", 0) > 0]
        return {"ok": not failures, "routes": routes, "failing_upstreams": failures}

    if local_validation_enabled():
        @mcp.tool
        def validate_caddyfile_text(caddyfile: str) -> dict[str, Any]:
            """Provision a trusted Caddyfile locally for validation without loading it."""
            return validate_caddyfile(caddyfile)

        @mcp.tool
        def adapt_caddyfile_text(caddyfile: str, dry_run: bool = False) -> dict[str, Any]:
            """Convert a trusted Caddyfile to JSON."""
            return adapt_caddyfile(caddyfile, dry_run=dry_run)

    if not _read_only():
        @mcp.tool
        def load_config(config: dict, dry_run: bool = True, if_match: str | None = None) -> Any:
            """Preview or replace Caddy's config. Pass the root ETag as if_match to reject stale writes."""
            return client.load_config(config, dry_run=dry_run, if_match=if_match)

        @mcp.tool
        def patch_config(
            path: str, value: Any, dry_run: bool = True,
            if_match: str | None = None, method: ConfigMethod = "PATCH",
        ) -> Any:
            """Preview or edit a config path. PATCH replaces, PUT creates/inserts, POST sets/appends, DELETE removes (pass null as value)."""
            return client.patch_config(path, value, dry_run=dry_run, if_match=if_match, method=method)

        @mcp.tool
        def stop_caddy(dry_run: bool = True) -> Any:
            """Stop the Caddy process via POST /stop. Defaults to dry_run."""
            return client.stop(dry_run=dry_run)

    return mcp


def main() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()
    if transport in {"http", "sse"}:
        host = os.environ.get("MCP_HOST", "127.0.0.1")
        try:
            port = int(os.environ.get("MCP_PORT", "8000"))
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise SystemExit("MCP_PORT must be an integer from 1 to 65535") from None
        try:
            loopback = ip_address(host).is_loopback
        except ValueError:
            loopback = host == "localhost"
        if not loopback and not os.environ.get("MCP_BEARER_TOKEN"):
            raise SystemExit("MCP_BEARER_TOKEN is required for non-loopback binds")
        build_server().run(transport=transport, host=host, port=port, middleware=get_sse_middleware())
    elif transport == "stdio":
        build_server().run()
    else:
        raise SystemExit("MCP_TRANSPORT must be 'stdio', 'http', or 'sse'")


if __name__ == "__main__":
    main()
