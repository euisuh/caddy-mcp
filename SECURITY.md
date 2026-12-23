# Security Policy

This MCP server can administer a Caddy instance through its admin API. Treat access to it as access to your Caddy admin console.

## Supported versions

The latest tagged release and the current `main` branch receive security fixes. Older releases are best-effort only.

## Reporting a vulnerability

Please open a private vulnerability report through GitHub Security Advisories if available, or contact the maintainer from the GitHub profile linked in the README.

Include:

- affected commit or version,
- deployment mode (`http`, `sse`, or `stdio`),
- whether the MCP endpoint or the Caddy admin API was reachable beyond localhost,
- reproduction steps,
- expected vs. actual impact.

## Deployment guidance

- Do not expose the MCP port or the Caddy admin API (`:2019`) to the public internet.
- Bind HTTP and SSE deployments to `127.0.0.1` on the host unless another trusted network boundary exists.
- HTTP and SSE runs default to `127.0.0.1`; Docker Compose binds the host port to localhost while the container listens on `0.0.0.0` internally.
- Set `MCP_BEARER_TOKEN` for HTTP and SSE deployments that can be reached beyond localhost.
- Set `CADDY_READ_ONLY=1` when the assistant only needs to inspect routes and upstreams.
- Write-mode clients can change the active Caddy config. The stop tool also requires `CADDY_ALLOW_STOP=1`. Keep write-mode clients limited to trusted operators.
- Structured config reads, previews, and diffs mask common credential fields and PEM strings unless `CADDY_EXPOSE_SECRETS=1`. Treat other config fields and diagnostic text as sensitive.
- Local Caddyfile adaptation and validation require `CADDY_ENABLE_LOCAL_VALIDATION=1` and write mode. Trust the input because Caddy can read files during adaptation, including through imports.
- HTTP and SSE buffer at most four incoming POST bodies per middleware instance. Each body is limited to 8 MiB and has a 10-second read deadline.
- The policy scan Action streams a single Caddyfile to a container with networking disabled, a read-only root filesystem, resource limits, and no checkout or host mounts. Use a standalone Caddyfile or provide adapted JSON to the CLI for configurations with external imports.
