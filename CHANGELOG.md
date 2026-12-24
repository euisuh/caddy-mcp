# Changelog

## Unreleased

- Added `explain_request`, an offline route tracer for live HTTP config (host, path, method, header, remote_ip, not matchers; route groups; responder handlers). Unsupported matchers and unsupplied inputs mark the trace incomplete.
- Added `lint_config`, `caddy://config` and `caddy://upstreams` resources, and `diff_fleet`.

## 0.2.0

- Added config previews, ETag-guarded writes, admin endpoint protection, and structured config drift previews.
- Added offline fleet drift reports with per-instance JSON Patch proposals.
- Bounded candidate inputs and previews, and required array-level ETags for structural array edits.
- Added proxy inventory, upstream health, diagnostics, optional local Caddyfile validation, and read-only mode.
- Excluded provisioning validation from read-only servers.
- Secured HTTP and SSE with Host and Origin checks and bearer auth for non-loopback binds.
- Added Docker sidecar packaging, MCP tool annotations, and release automation for PyPI, GHCR, and the MCP Registry.
- Added the registry's `caddy-mcp-server` command and gated tagged releases on CI and hash-locked build dependencies.

## 0.1.0

- Initial tagged release before automated publication.
