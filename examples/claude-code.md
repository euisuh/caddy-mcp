# Claude Code

Run locally over stdio:

```bash
claude mcp add caddy --env CADDY_ADMIN_URL=http://127.0.0.1:2019 -- caddy-mcp
```

Run over Streamable HTTP:

```bash
MCP_TRANSPORT=http caddy-mcp
claude mcp add --transport http caddy http://127.0.0.1:8000/mcp
```

Read-only (no `load_config`/`patch_config`/`stop_caddy`):

```bash
claude mcp add caddy --env CADDY_ADMIN_URL=http://127.0.0.1:2019 --env CADDY_READ_ONLY=1 -- caddy-mcp
```

With `MCP_BEARER_TOKEN` set on the HTTP server:

```bash
claude mcp add --transport http caddy http://127.0.0.1:8000/mcp --header "Authorization: Bearer $MCP_BEARER_TOKEN"
```
