# Security Policy

This MCP server can administer a Caddy instance through its admin API. Treat it like an admin console, not like a public web app.

## Supported versions

The latest tagged release and the current `main` branch receive security fixes. Older releases are best-effort only.

## Reporting a vulnerability

Please open a private vulnerability report through GitHub Security Advisories if available, or contact the maintainer from the GitHub profile linked in the README.

Include:

- affected commit or version,
- deployment mode (`sse` sidecar or `stdio`),
- whether the MCP endpoint or the Caddy admin API was reachable beyond localhost,
- reproduction steps,
- expected vs. actual impact.

## Deployment guidance

- Do not expose the MCP port or the Caddy admin API (`:2019`) to the public internet.
- Bind SSE deployments to `127.0.0.1` on the host unless another trusted network boundary exists.
- Bare SSE runs default to `127.0.0.1`; Docker Compose binds the host port to localhost while the container listens on `0.0.0.0` internally.
- Set `MCP_BEARER_TOKEN` for SSE deployments that can be reached beyond localhost.
- Set `CADDY_READ_ONLY=1` when the assistant only needs to inspect routes and upstreams.
- Assume any MCP client that can reach this server can replace or patch the active Caddy config, or stop Caddy, unless read-only mode is on.
