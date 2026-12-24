# Offline Caddy policy checks

Install `caddy-mcp-server` and run the scanner from the repository root. It reads one UTF-8 Caddy JSON file up to 1 MiB. For a Caddyfile, use `caddy adapt --config Caddyfile > caddy.json` in a trusted checkout before scanning.

```sh
caddy-policy-scan caddy.json > caddy.sarif
```

| Rule | Finding |
| --- | --- |
| `CADDY001` | Enabled admin listener explicitly binds all interfaces, for example `:2019`. |
| `CADDY002` | A reverse proxy under `apps` sets `transport.tls.insecure_skip_verify` to true. |
| `CADDY003` | A file server enables directory browsing with a `browse` object. |
| `CADDY004` | HTTP server static trusted proxies or reverse proxy trusted proxies include an IPv4 or IPv6 zero-prefix CIDR. |
| `CADDY005` | The standard plaintext admin endpoint explicitly binds a non-loopback address. Wildcard binds use `CADDY001`. Caddy’s separate `admin.remote` endpoint enforces mTLS. |
| `CADDY006` | A TLS automation policy uses the internal issuer for an explicit public-looking DNS subject. |
| `CADDY007` | A server with TLS connection policies or a listener on the HTTPS port has no detected HSTS header set or added by a route handler. |
| `CADDY008` | A static HTTP reverse proxy dials a globally routable IP literal without TLS. |
| `CADDY009` | A file server lacks a `.*` basename glob in its hide list. |
| `CADDY010` | One response header handler explicitly sets or adds both a wildcard CORS origin and credentials. Browsers reject this combination for credentialed requests. |
| `CADDY011` | A route is unreachable: an earlier route in the same list has identical matchers (or none) and ends the request (`terminal` or a responding handler), or shares the later route's `group`. Matchers are compared as exact JSON, so subset relationships are not detected. |

The HTTPS, hostname, and file-serving checks use explicit config signals. They cannot establish header coverage per route, resolve DNS, or account for filesystem permissions and external proxies. See [Caddy admin configuration](https://caddyserver.com/docs/json/admin/) and [Automatic HTTPS](https://caddyserver.com/docs/automatic-https).

The scan emits one file-level SARIF 2.1.0 result per triggered rule. It checks explicit JSON settings offline without provisioning modules or contacting Caddy. A successful scan exits 0. Add `--fail-on-findings` for exit 1 when any rule triggers. Input errors exit 2.

The MCP `lint_config` tool returns the same findings as `{rule_id, message}` objects. Load previews scan the complete candidate. Patch previews compare findings before and after simulating the edit on the root config and return newly triggered rules. Findings are advisory and do not block applies.

In a GitHub Actions job with the checkout and package already installed, add the following steps and grant the job `security-events: write`. Use a repository-relative input path so GitHub can attach alerts to the source file.

```yaml
- run: caddy-policy-scan caddy.json > caddy.sarif
- uses: github/codeql-action/upload-sarif@v4
  with:
    sarif_file: caddy.sarif
```

See [GitHub's SARIF upload guide](https://docs.github.com/en/code-security/how-tos/find-and-fix-code-vulnerabilities/integrate-with-existing-tools/upload-sarif-file) for repository availability and permissions.

## GitHub Action for Caddyfiles

Use a Linux runner with Docker. The Action takes one repository-relative Caddyfile and returns a `sarif` output path. The adaptation container receives the file on stdin and has no workspace mounts or network access. Unmatched import globs fail the scan. External imports require preparing a standalone input or using the JSON workflow above.

For standalone Caddyfiles, SARIF points to an unambiguous `tls internal` directive or `browse` token in a `file_server` directive. Ambiguous matches, imports, other rules, and JSON scans use file-level locations.

```yaml
permissions:
  contents: read
  security-events: write

jobs:
  caddy-policy:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: euisuh/caddy-mcp@main
        id: policy
        with:
          caddyfile: Caddyfile
      - uses: github/codeql-action/upload-sarif@v4
        with:
          sarif_file: ${{ steps.policy.outputs.sarif }}
```

Pin the Action to a reviewed commit for stable builds. To fail the scan step on findings, set `fail-on-findings: 'true'`. The Action still sets its SARIF output in that case. Add an upload condition that checks for the output if alerts should also upload after a failing scan.
