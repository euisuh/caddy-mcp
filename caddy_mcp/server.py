from __future__ import annotations

import os
from contextlib import asynccontextmanager
from ipaddress import ip_address
from typing import Any
from urllib.parse import urlsplit

from fastmcp import FastMCP
from starlette.middleware import Middleware

from caddy_mcp.auth import AllowedHostsMiddleware, BearerTokenAuthMiddleware, HealthCheckMiddleware
from caddy_mcp.caddyfile import adapt_caddyfile, local_validation_enabled, validate_caddyfile
from caddy_mcp.client import CaddyAdminClient, CaddyAPIError, ConfigMethod, diff_fleet
from caddy_mcp.http import RequestBodyLimitMiddleware
from caddy_mcp.policy import policy_findings
from caddy_mcp.trace import trace_request
from caddy_mcp.validation import bounded_json, redact, redact_diagnostics


def _boolean_setting(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean (1/0, true/false, yes/no, on/off)")


def get_sse_middleware(port: int = 8000) -> list[Middleware]:
    hosts = {f"{host}:{port}" for host in ("localhost", "127.0.0.1", "[::1]")}
    for value in os.environ.get("MCP_ALLOWED_HOSTS", "").split(","):
        authority = value.strip().lower()
        if not authority:
            continue
        parsed = urlsplit(f"//{authority}")
        if (parsed.netloc != authority or not parsed.hostname or parsed.username is not None
                or any(ch.isspace() or ch in "?#\\%*" for ch in authority)
                or authority.endswith(":") or parsed.port == 0):
            raise ValueError("MCP_ALLOWED_HOSTS must contain comma-separated hostnames or host:port entries")
        hosts.add(authority)
    middleware = [Middleware(HealthCheckMiddleware), Middleware(AllowedHostsMiddleware, hosts=hosts)]
    token = os.environ.get("MCP_BEARER_TOKEN")
    if token:
        middleware.append(Middleware(BearerTokenAuthMiddleware, token=token))
    middleware.append(Middleware(RequestBodyLimitMiddleware))
    return middleware


def build_server() -> FastMCP:
    read_only = _boolean_setting("CADDY_READ_ONLY")
    require_etag = _boolean_setting("CADDY_REQUIRE_ETAG", default=not read_only)
    local_validation = local_validation_enabled()
    expose_secrets = _boolean_setting("CADDY_EXPOSE_SECRETS")
    try:
        timeout = float(os.environ.get("CADDY_ADMIN_TIMEOUT", "10"))
        if not 0 < timeout < float("inf"):
            raise ValueError
    except ValueError:
        raise SystemExit("CADDY_ADMIN_TIMEOUT must be a positive number of seconds") from None
    client = CaddyAdminClient(os.environ.get("CADDY_ADMIN_URL"), timeout=timeout, expose_secrets=expose_secrets)

    @asynccontextmanager
    async def lifespan(_server):
        try:
            yield
        finally:
            client.close()

    mcp = FastMCP("caddy-mcp", lifespan=lifespan)

    @mcp.tool(annotations={"readOnlyHint": True})
    def lint_config(config: dict) -> list[dict[str, str]]:
        """Scan candidate Caddy JSON for advisory policy findings without contacting Caddy."""
        bounded_json(config)
        return policy_findings(config)

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_config(path: str = "") -> Any:
        """Read Caddy's active JSON config, optionally below /config/{path}."""
        return client.get_config(path)

    @mcp.tool(annotations={"readOnlyHint": True})
    def list_reverse_proxy_upstreams() -> list[dict[str, Any]]:
        """Summarize host matchers and reverse_proxy upstreams from the active config."""
        return client.reverse_proxy_upstreams()

    @mcp.tool(annotations={"readOnlyHint": True})
    def get_upstream_health() -> list[dict[str, Any]]:
        """Live reverse_proxy upstream status (address, in-flight requests, failures) via GET /reverse_proxy/upstreams."""
        return client.upstream_health()

    @mcp.tool(annotations={"readOnlyHint": True})
    def explain_request(
        host: str, path: str, method: str = "GET", headers: dict[str, str | list[str]] | None = None,
        remote_ip: str | None = None, server: str | None = None,
    ) -> dict[str, Any]:
        """Trace which live HTTP routes, handlers and upstreams a request would hit. Reports unsupported matchers."""
        return client._visible(trace_request(client._request("GET", "/config/") or {}, host, path, method, headers, remote_ip, server))

    @mcp.resource("caddy://config")
    def config_resource() -> dict[str, Any]:
        return client.get_config()

    @mcp.resource("caddy://upstreams")
    def upstreams_resource() -> list[dict[str, Any]]:
        return client.upstream_health()

    @mcp.tool(annotations={"readOnlyHint": True})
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

    if local_validation and not read_only:
        @mcp.tool
        def validate_caddyfile_text(caddyfile: str) -> dict[str, Any]:
            """Provision a trusted Caddyfile locally for validation without loading it."""
            result = validate_caddyfile(caddyfile)
            return result if expose_secrets else redact_diagnostics(result)

        @mcp.tool(annotations={"readOnlyHint": True})
        def adapt_caddyfile_text(caddyfile: str, dry_run: bool = False) -> dict[str, Any]:
            """Convert a trusted Caddyfile to JSON."""
            result = adapt_caddyfile(caddyfile, dry_run=dry_run)
            return result if expose_secrets else redact(result)

    @mcp.tool(annotations={"readOnlyHint": True})
    def diff_config(config: dict | None = None, caddyfile_text: str | None = None) -> dict[str, Any]:
        """Compare candidate config to live config. Returns a bounded JSON Patch and the root ETag."""
        if (config is None) == (caddyfile_text is None):
            raise ValueError("Provide exactly one of config or caddyfile_text.")
        if caddyfile_text is not None:
            if not local_validation or read_only:
                raise ValueError("Comparing Caddyfile text requires write mode and CADDY_ENABLE_LOCAL_VALIDATION.")
            adapted = adapt_caddyfile(caddyfile_text)
            if not adapted["ok"]:
                return adapted if expose_secrets else redact(adapted)
            config = adapted["config"]
        return client.diff_config(config)

    @mcp.tool(name="diff_fleet", annotations={"readOnlyHint": True})
    def compare_fleet(desired: dict, snapshots: dict[str, dict]) -> dict[str, Any]:
        """Compare named snapshots with a shared desired config."""
        return diff_fleet(desired, snapshots, expose_secrets=expose_secrets)

    if not read_only:
        @mcp.tool(annotations={"destructiveHint": True})
        def load_config(
            config: dict, dry_run: bool = True, if_match: str | None = None, allow_admin_change: bool = False,
        ) -> Any:
            """Preview or replace Caddy's config. Pass the root ETag as if_match to reject stale writes."""
            if require_etag and not dry_run and not if_match:
                raise ValueError("Applying load_config requires if_match from a root config read or preview.")
            return client.load_config(config, dry_run=dry_run, if_match=if_match, allow_admin_change=allow_admin_change)

        @mcp.tool(annotations={"destructiveHint": True})
        def patch_config(
            path: str, value: Any, dry_run: bool = True,
            if_match: str | None = None, method: ConfigMethod = "PATCH", allow_admin_change: bool = False,
        ) -> Any:
            """Preview or edit a config path. PATCH replaces, PUT creates/inserts, POST sets/appends, DELETE removes (pass null as value)."""
            if require_etag and not dry_run and not if_match:
                raise ValueError("Applying patch_config requires if_match from the affected config scope.")
            return client.patch_config(
                path, value, dry_run=dry_run, if_match=if_match, method=method, allow_admin_change=allow_admin_change,
            )

    if not read_only and _boolean_setting("CADDY_ALLOW_STOP"):
        @mcp.tool(annotations={"destructiveHint": True, "idempotentHint": False})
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
        build_server().run(transport=transport, host=host, port=port, middleware=get_sse_middleware(port))
    elif transport == "stdio":
        build_server().run()
    else:
        raise SystemExit("MCP_TRANSPORT must be 'stdio', 'http', or 'sse'")


if __name__ == "__main__":
    main()
