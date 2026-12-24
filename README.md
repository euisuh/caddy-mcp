# Caddy MCP

<!-- mcp-name: io.github.euisuh/caddy-mcp -->

[![CI](https://github.com/euisuh/caddy-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/euisuh/caddy-mcp/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

MCP server for safely inspecting and operating a local Caddy admin API. Built for homelab and personal-infra workflows where an AI assistant should be able to inspect active routes, validate Caddyfile snippets, and preview admin-API mutations before applying them.

## Why Caddy MCP?

Inspect routes and upstream health from your MCP client. Preview changes before applying them, pass the ETag to protect against concurrent edits, or expose only inspection tools in read-only mode.

![Terminal demo of a Caddy health check, a log-level preview and apply, and a 412 on replay with the old ETag](docs/demo.gif)

## Tools

| Tool | Purpose |
|---|---|
| `get_config` | Read `{config, etag}` for the root or a config subpath |
| `list_reverse_proxy_upstreams` | List proxy routes, host matchers, and upstreams |
| `get_upstream_health` | Read recorded upstream requests and failures |
| `doctor` | Check Caddy connectivity and report proxy routes and upstreams with recorded failures |
| `validate_caddyfile_text` | Validate a trusted Caddyfile with the local Caddy binary |
| `adapt_caddyfile_text` | Convert a trusted Caddyfile to JSON |
| `diff_config` | Compare candidate JSON or trusted Caddyfile text to live config and return a JSON Patch |
| `diff_fleet` | Compare named config snapshots against a shared JSON baseline and propose per-instance patches |
| `explain_request` | Trace which live routes, handlers and upstream a request would hit |
| `lint_config` | Scan candidate Caddy JSON for advisory policy findings offline |
| `load_config` | Preview validation and top-level changes, or replace the active config |
| `patch_config` | Preview or edit a node: PATCH replaces, PUT creates or inserts, POST sets or appends, DELETE removes (pass `null` as value) |
| `stop_caddy` | Preview or stop Caddy when explicitly enabled |

MCP resources `caddy://config` and `caddy://upstreams` expose active config and upstream health.

## Configuration

| Variable | Default | Effect |
|---|---|---|
| `CADDY_ADMIN_URL` | `http://127.0.0.1:2019` | Caddy admin API base URL or Unix socket address such as `unix//run/caddy/admin.sock` |
| `CADDY_READ_ONLY` | `0` | `1` hides mutation and provisioning validation tools. Compose defaults to `1`. |
| `CADDY_REQUIRE_ETAG` | `1` in write mode | Requires `if_match` to apply `load_config` and `patch_config`. |
| `CADDY_EXPOSE_SECRETS` | `0` | `1` includes raw values in config reads, previews, and diffs. |
| `CADDY_ALLOW_STOP` | `0` | `1` registers `stop_caddy` in write mode. |
| `CADDY_ENABLE_LOCAL_VALIDATION` | unset | `1` enables local Caddyfile tools and JSON validation in load previews for trusted inputs |
| `CADDY_ADMIN_TIMEOUT` | `10` | Admin API timeout in seconds; must be > 0. Raise it for large `/load` bodies or slow sockets. |
| `MCP_TRANSPORT` | `stdio` | `stdio`, Streamable HTTP (`http`), or legacy `sse` |
| `MCP_HOST` / `MCP_PORT` | `127.0.0.1` / `8000` | HTTP/SSE bind address and port |
| `MCP_ALLOWED_HOSTS` | unset | Comma-separated extra HTTP authorities, such as `mcp.example.com,proxy.local:8443`. Include the port when clients send one. |
| `MCP_BEARER_TOKEN` | unset | Required for non-loopback binds. Authenticate with `Authorization: Bearer <token>`. |

The read-only, ETag, secret exposure, and stop settings accept `1/0`, `true/false`, `yes/no`, and `on/off`. Invalid values stop startup.

Opt-in local validation requires a POSIX shell and a `caddy` binary on `PATH`. Match the binary's modules to the target Caddy instance. A load preview reports `validation.valid: null` when local validation is disabled.

## Request tracing

`explain_request(host, path, method="GET", headers=None, remote_ip=None, server=None)` walks the live HTTP routes in order and returns the matched route indexes, the handlers that would run, and the `reverse_proxy` upstreams that would answer. Route `group`s (Caddyfile `handle`) run first match only, and responding handlers (`reverse_proxy`, `static_response`, `file_server` unless `pass_thru`, `error`, `redir`) end the trace; a `terminal` route ends the whole request, even inside a `subroute`, as in Caddy. Handlers outside a known pass-through set (for example `authentication`, `copy_response`) mark the trace incomplete; `invoke` follows `named_routes`. Matched routes are listed parent first. The request path is matched without its query string. It understands `host`, `path`, `method`, `header`, `remote_ip` and `not` matchers, `subroute` nesting and `terminal` routes. Unsupported matchers (for example `expression`) and `remote_ip`/`header` matchers when no `remote_ip`/`headers` were supplied and handlers that change later matching (`rewrite`, `vars`, `map`) set `complete: false` instead of guessing. Read-only; handler values are redacted unless `CADDY_EXPOSE_SECRETS=1`.

## Fleet drift review

Keep a desired JSON config in version control. Collect each instance's active `config` with `get_config` from its own MCP connection, then pass the configs to `diff_fleet` under stable instance names.

```json
{
  "desired": {"logging": {"logs": {"default": {"level": "INFO"}}}},
  "snapshots": {
    "edge-west": {"logging": {"logs": {"default": {"level": "DEBUG"}}}},
    "edge-east": {"logging": {"logs": {"default": {"level": "INFO"}}}}
  }
}
```

This call reports `edge-west` as drifted and proposes replacing `/logging/logs/default/level` with `INFO`. The tool compares up to 16 snapshots offline, including in read-only mode. Each patch contains at most 200 operations. The shared response budget can truncate patches or mark later reports as `skipped`. The `drifted` list still covers all supplied snapshots. Review the proposals before applying changes through each instance's ETag-protected workflow. Compare full snapshots against a baseline shared by those instances.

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
{"dry_run":true,"method":"PATCH","path":"/config/apps/http/servers/demo/routes/0/handle/0/upstreams/0/dial","value":"app:4000","before":"app:3000","after":"app:4000","etag":"\"/config/ e6734efee1d0e52f\"","warnings":[],"policy_findings":[],"new_findings":[]}

> patch_config({"path":"apps/http/servers/demo/routes/0/handle/0/upstreams/0/dial","value":"app:4000","dry_run":false,"if_match":"\"/config/ e6734efee1d0e52f\""})
{"ok":true}

> get_upstream_health({})
[{"address":"app:4000","num_requests":0,"fails":0}]
```

To review config drift, pass `config` or `caddyfile_text` to `diff_config`. Caddyfile adaptation requires write mode, local validation, and trusted input. The result contains the root ETag and up to 200 RFC 6902 operations. When `truncated` is true, the list is partial. Apply the full candidate with `load_config` and the returned ETag.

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
- Applies require an ETag by default. Pass a root ETag to `load_config` and use the preview ETag for `patch_config`. Patch previews return the ETag from a single root snapshot. For indexed writes with an ETag obtained separately, the ETag must cover the path before the first numeric segment or an ancestor. Bulk append uses POST to an array path ending in `/...`, with an array payload and a root ETag. A stale ETag causes HTTP 412. Re-read the config before retrying a stale or unknown-outcome write. Guarded full replacements use Caddy's `/config/` endpoint. [Caddy API concurrency documentation](https://caddyserver.com/docs/api#concurrent-config-changes)
- Candidate JSON and Caddyfile text are limited to 1 MiB, including the combined fleet input. JSON nesting is capped at 64 levels. Patch previews and applies check the resulting root. Applies use the checked snapshot's root ETag, even when the caller's ETag is optional. Serialized previews and proxy inventories are capped at 4 MiB. HTTP and SSE reject POST bodies larger than 8 MiB with HTTP 413.
- Previews warn when a change could disrupt the admin API. Pass `allow_admin_change=True` to apply an admin change or edit the config root with `patch_config`. Use `load_config` to replace the root while preserving the admin settings.
- Leave local validation disabled for untrusted input. The subprocess has a scrubbed environment, a temporary home and working directory, a 15-second timeout, and caps on input and output. At most two validations run concurrently; further callers get "busy". Caddy can still read files accessible to its OS user and provision modules during validation.
- Structured config output redacts PEM strings and values under keys ending in token, secret, password, passphrase, or key. It also redacts Authorization, Proxy-Authorization, Cookie, Set-Cookie, X-API-Key, and X-Auth-Token at any depth, case-insensitively. Markers use a process-local HMAC key, so run fleet snapshot reads and comparisons in the same MCP server process. Load and patch inputs reject these markers. Use a targeted patch to preserve credentials elsewhere in the config.
- With secret exposure disabled, validation responses omit stdout and mask bearer credentials and common quoted JSON secret fields in stderr.
- Admin requests ignore environment proxy settings and reject redirects. Responses must be uncompressed and are capped at 16 MiB. An unreadable mutation response can mean the write already happened. Re-read config before retrying. Error responses expose at most 500 characters from Caddy's JSON `error` field. Treat config, validation output, and errors as sensitive.
- HTTP/SSE requests require an allowed Host and, when sent, an allowed Origin. The default authorities are `localhost`, `127.0.0.1`, and `[::1]` at the configured port. Bearer auth applies to MCP endpoints when configured. `/healthz` skips the Host check and needs no token, so probes using a pod IP work.

## Offline policy checks

`lint_config({"config": {...}})` scans a complete candidate, including in read-only mode. Load previews include the same advisory `policy_findings`. Patch previews simulate the edit on the root snapshot and report newly triggered rule IDs in `new_findings`. The existing `policy_findings` field returns the same list.

Run `caddy-policy-scan caddy.json > caddy.sarif` for SARIF output. See the [policy scanner guide](docs/policy-scan.md) for the rules, the standalone GitHub Action for Caddyfiles, and CI exit codes.

## Development

```bash
pip install -e . -r requirements-dev.txt
ruff check .
pytest -q
python -m build --sdist --wheel
twine check dist/*
python tests/smoke_registry.py dist/*.whl  # requires uvx on PATH
```

Refresh the Linux dependency lock when container dependencies change:

```bash
printf '%s\n' 'setuptools>=77,<83' | uv pip compile pyproject.toml - \
  --python-version 3.12 --python-platform linux --generate-hashes --output-file requirements-container.txt
docker build .
```

Run `vhs docs/demo.tape` from the checkout with the development environment active and Caddy on `PATH` to record the same MCP session against an isolated live Caddy. The checked-in preview uses a mocked admin API.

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

The `v0.1.0` tag predates release CI. The first automated release uses `v0.2.0`. See [the changelog](CHANGELOG.md).

Before pushing the first release tag:

1. Create the `pypi` GitHub environment.
2. Add a pending PyPI Trusted Publisher for project `caddy-mcp-server`, repository `euisuh/caddy-mcp`, workflow `release.yml`, and environment `pypi`.
3. Match the version in `pyproject.toml`, `caddy_mcp/__init__.py`, and `server.json`, then push the new `v<version>` tag.

Release runs CI against the tagged commit before building with the hash-locked dependencies in `requirements-release.txt`. The workflow builds distributions without publishing credentials, then publishes to PyPI. GHCR, GitHub Releases, and the MCP Registry publish after PyPI succeeds. After publication, launch with `uvx caddy-mcp-server`.

## License

MIT
