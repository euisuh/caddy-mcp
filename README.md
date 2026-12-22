# Caddy MCP

MCP server for safely inspecting and operating a local Caddy admin API. Built for homelab and personal-infra workflows where an AI assistant should be able to inspect active routes, validate Caddyfile snippets, and preview admin-API mutations before applying them.

## Why Caddy MCP?

Inspect routes and upstream health from your MCP client. Preview changes before applying them, pass the ETag to protect against concurrent edits, or expose only inspection tools in read-only mode.

## Tools

| Tool | Purpose |
|---|---|
| `get_config` | Read `{config, etag}` for the root or a config subpath |
| `list_reverse_proxy_upstreams` | List proxy routes, host matchers, and upstreams |
| `get_upstream_health` | Read recorded upstream requests and failures |
| `doctor` | Check Caddy connectivity and report proxy routes and upstreams with recorded failures |
| `validate_caddyfile_text` | Validate a trusted Caddyfile with the local Caddy binary |
| `adapt_caddyfile_text` | Convert a trusted Caddyfile to JSON |
| `load_config` | Preview validation and top-level changes, or replace the active config |
| `patch_config` | Preview or edit a node: PATCH replaces, PUT creates or inserts, POST sets or appends, DELETE removes (pass `null` as value) |
| `stop_caddy` | Preview or stop Caddy |

MCP resources `caddy://config` and `caddy://upstreams` expose active config and upstream health.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `CADDY_ADMIN_URL` | `http://127.0.0.1:2019` | Caddy admin API base URL |
| `CADDY_READ_ONLY` | unset | `1` hides mutation tools. Compose defaults to `1`. |
| `CADDY_ENABLE_LOCAL_VALIDATION` | unset | `1` enables local Caddyfile tools and JSON validation in load previews for trusted inputs |
| `MCP_TRANSPORT` | `stdio` | `stdio`, Streamable HTTP (`http`), or legacy `sse` |
| `MCP_HOST` / `MCP_PORT` | `127.0.0.1` / `8000` | HTTP/SSE bind address and port |
| `MCP_BEARER_TOKEN` | unset | Required for non-loopback binds. Authenticate with `Authorization: Bearer <token>`. |

Opt-in local validation requires a POSIX shell and a `caddy` binary on `PATH`. Match the binary's modules to the target Caddy instance. A load preview reports `validation.valid: null` when local validation is disabled.

## Quick start

Not published on PyPI. Run it straight from GitHub with [uv](https://docs.astral.sh/uv/) (Python 3.12+):

```bash
CADDY_ADMIN_URL=http://127.0.0.1:2019 uvx --from git+https://github.com/euisuh/caddy-mcp caddy-mcp
```

Or from a checkout:

```bash
git clone https://github.com/euisuh/caddy-mcp.git
cd caddy-mcp
python -m venv .venv
. .venv/bin/activate
pip install -e .
CADDY_ADMIN_URL=http://127.0.0.1:2019 caddy-mcp
```

For Streamable HTTP:

```bash
MCP_TRANSPORT=http caddy-mcp
claude mcp add --transport http caddy http://127.0.0.1:8000/mcp
```

## Client configuration

Claude Code (stdio):

```bash
claude mcp add caddy --env CADDY_ADMIN_URL=http://127.0.0.1:2019 -- caddy-mcp
```

Claude Desktop (`claude_desktop_config.json`), using the `caddy-mcp` script from a virtualenv where the package is installed:

```json
{
  "mcpServers": {
    "caddy": {
      "command": "/path/to/caddy-mcp/.venv/bin/caddy-mcp",
      "env": { "CADDY_ADMIN_URL": "http://127.0.0.1:2019", "CADDY_READ_ONLY": "1" }
    }
  }
}
```

Drop `CADDY_READ_ONLY` to expose the dry-run-by-default mutating tools. More in [`examples/`](examples/).

## Example session

This MCP session against a test fixture changes one proxy upstream. Pass the ETag from the preview into the apply call.

```text
> list_reverse_proxy_upstreams({})
[{"server":"demo","route_index":0,"hosts":["app.home.lan"],"upstreams":[{"dial":"app:3000"}]}]

> patch_config({"path":"apps/http/servers/demo/routes/0/handle/0/upstreams/0/dial","value":"app:4000"})
{"dry_run":true,"method":"PATCH","path":"/config/apps/http/servers/demo/routes/0/handle/0/upstreams/0/dial","value":"app:4000","before":"app:3000","after":"app:4000","etag":"\"/config/apps/http/servers/demo/routes/0/handle/0/upstreams/0/dial be52e21e\""}

> patch_config({"path":"apps/http/servers/demo/routes/0/handle/0/upstreams/0/dial","value":"app:4000","dry_run":false,"if_match":"\"/config/apps/http/servers/demo/routes/0/handle/0/upstreams/0/dial be52e21e\""})
{"ok":true}

> get_upstream_health({})
[{"address":"app:4000","num_requests":0,"fails":0}]
```

## Docker sidecar

The sidecar includes Caddy, serves Streamable HTTP on `http://127.0.0.1:8000/mcp`, and defaults to read-only. Export a strong `MCP_BEARER_TOKEN` before starting it.

For Caddy running on the Docker host, make its admin endpoint reachable only from the sidecar's network. Bind to the Docker-facing interface if possible. If you bind to all interfaces, firewall TCP 2019 before starting Caddy and allow only the loopback and sidecar interfaces or networks. The admin endpoint has no built-in auth in this setup.

```caddyfile
{
    admin 0.0.0.0:2019 {
        origins host.docker.internal:2019 localhost:2019 127.0.0.1:2019
    }
}
```

```bash
docker compose up --build
claude mcp add --transport http caddy http://127.0.0.1:8000/mcp --header "Authorization: Bearer $MCP_BEARER_TOKEN"
```

If Caddy is already on a private Docker network, connect the sidecar to that network and set `CADDY_ADMIN_URL` and Caddy's allowed origins to match its service name and port. After the first image is published, set `CADDY_MCP_IMAGE=ghcr.io/euisuh/caddy-mcp:<tag>` and use `docker compose up --no-build --pull always`.

## Safety model

- Mutation tools default to previews. Keep `CADDY_READ_ONLY=1` for inspection-only deployments.
- Pass a root ETag to `load_config` or an ETag from the affected config scope to `patch_config`. A stale ETag causes HTTP 412. Read again before retrying. Guarded full replacements use Caddy's `/config/` endpoint. [Caddy API concurrency documentation](https://caddyserver.com/docs/api#concurrent-config-changes)
- Leave local validation disabled for untrusted input. The subprocess has a scrubbed environment, a temporary home and working directory, a 15-second timeout, and caps on input, output and concurrent checks. Caddy can still read files accessible to its OS user and provision modules during validation.
- Admin requests ignore environment proxy settings and reject redirects. Error responses expose at most 500 characters from Caddy's JSON `error` field. Treat config, validation output, and errors as sensitive.
- HTTP/SSE requests use bearer auth when configured. `/healthz` remains unauthenticated.

## Development

```bash
pip install -e . -r requirements-dev.txt
ruff check .
pytest -q
python -m build --sdist --wheel
twine check dist/*
```

Refresh the Linux dependency lock when container dependencies change:

```bash
printf '%s\n' 'setuptools>=77,<83' | uv pip compile pyproject.toml - \
  --python-version 3.12 --python-platform linux --generate-hashes --output-file requirements-container.txt
docker build .
```

## Live smoke against a local Caddy

```bash
CADDY_ADMIN_URL=http://127.0.0.1:2019 python - <<'PY'
import asyncio
from fastmcp import Client
from caddy_mcp.server import build_server

async def main():
    async with Client(build_server()) as client:
        print([tool.name for tool in await client.list_tools()])
        print((await client.call_tool('list_reverse_proxy_upstreams', {})).data)
        print((await client.call_tool('get_upstream_health', {})).data)

asyncio.run(main())
PY
```

## Releases

Set up the `pypi` GitHub environment and configure PyPI Trusted Publishing for `euisuh/caddy-mcp`, workflow `release.yml`, environment `pypi`. Push a new `v<version>` tag matching `pyproject.toml` to publish the Python package, GHCR image, and GitHub release. Once the first package is published, install with `uvx --from caddy-mcp-server caddy-mcp`.

## License

MIT
