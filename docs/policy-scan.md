# Offline Caddy JSON policy checks

Install `caddy-mcp-server` and run the scanner from the repository root. It reads one UTF-8 Caddy JSON file up to 1 MiB. For a Caddyfile, use `caddy adapt --config Caddyfile > caddy.json` in a trusted checkout before scanning.

```sh
caddy-policy-scan caddy.json > caddy.sarif
```

| Rule | Finding |
| --- | --- |
| `CADDY001` | Enabled admin listener explicitly binds all interfaces, for example `:2019`. |
| `CADDY002` | A reverse proxy under `apps` sets `transport.tls.insecure_skip_verify` to true. |
| `CADDY003` | A file server enables directory browsing with a `browse` object. |
| `CADDY004` | Static trusted proxies include `0.0.0.0/0` or `::/0`. |

The scan emits one file-level SARIF 2.1.0 result per triggered rule. It checks explicit JSON settings offline without provisioning modules or contacting Caddy. A successful scan exits 0. Add `--fail-on-findings` for exit 1 when any rule triggers. Input errors exit 2.

The MCP `lint_config` tool returns the same findings as `{rule_id, message}` objects. Load previews scan the complete candidate. Patch previews scan the submitted subtree. Findings are advisory and do not block applies.

In a GitHub Actions job with the checkout and package already installed, add the following steps and grant the job `security-events: write`. Use a repository-relative input path so GitHub can attach alerts to the source file.

```yaml
- run: caddy-policy-scan caddy.json > caddy.sarif
- uses: github/codeql-action/upload-sarif@v4
  with:
    sarif_file: caddy.sarif
```

See [GitHub's SARIF upload guide](https://docs.github.com/en/code-security/how-tos/find-and-fix-code-vulnerabilities/integrate-with-existing-tools/upload-sarif-file) for repository availability and permissions.
