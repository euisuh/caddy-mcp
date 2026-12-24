"""Offline Caddy JSON policy checks with SARIF output."""

import argparse
import json
import re
import sys
from ipaddress import ip_address, ip_network
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from caddy_mcp.caddyfile import adapt_caddyfile
from caddy_mcp.validation import MAX_CONFIG_BYTES, bounded_json, validate_json_object

RULES = {
    "CADDY001": "The admin endpoint listens on all interfaces.",
    "CADDY002": "A reverse proxy disables upstream TLS certificate verification.",
    "CADDY003": "A file server enables directory browsing.",
    "CADDY004": "An HTTP server or reverse proxy trusts all proxies for an IP family.",
    "CADDY005": "The plaintext admin listener binds a non-loopback address.",
    "CADDY006": "An internal issuer is configured for a public-looking DNS name.",
    "CADDY007": "An HTTPS server has no detected Strict-Transport-Security header.",
    "CADDY008": "A reverse proxy uses plaintext HTTP to a globally routable IP address.",
    "CADDY009": "A file server does not hide dotfiles with a basename glob.",
    "CADDY010": "A response header handler combines a wildcard CORS origin with credentials.",
    "CADDY011": "A route can never run because an earlier route in the same list always matches first.",
}


def _objects(value: object) -> Iterator[dict]:
    pending = [iter((value,))]
    while pending:
        for node in pending[-1]:
            if isinstance(node, dict):
                yield node
                pending.append(iter(node.values()))
                break
            if isinstance(node, list):
                pending.append(iter(node))
                break
        else:
            pending.pop()


def _all_addresses(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return ip_network(value, strict=False).prefixlen == 0
    except ValueError:
        return False


def _ip(host: str):
    try:
        return ip_address(host.removeprefix("[").removesuffix("]"))
    except ValueError:
        return None


def _public_name(name: object) -> bool:
    if not isinstance(name, str):
        return False
    host = name.lower().rstrip(".")
    return "." in host and _ip(host) is None and not host.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home.arpa", ".test", ".invalid", ".example")
    )


def _public_dial(upstream: object) -> bool:
    if not isinstance(upstream, dict) or not isinstance(dial := upstream.get("dial"), str):
        return False
    network, _, address = dial.rpartition("/")
    host, separator, _ = address.rpartition(":")
    ip = _ip(host) if separator else None
    return network in {"", "tcp", "tcp4", "tcp6"} and ip is not None and ip.is_global and not ip.is_multicast


def _has_hsts(node: dict) -> bool:
    response = node.get("response")
    if node.get("handler") != "headers" or not isinstance(response, dict):
        return False
    for action in ("set", "add"):
        headers = response.get(action)
        if isinstance(headers, dict) and any(key.casefold() == "strict-transport-security" for key in headers):
            return True
    return False


def _wildcard_credentialed_cors(node: dict) -> bool:
    response = node.get("response")
    if node.get("handler") != "headers" or not isinstance(response, dict):
        return False
    headers: dict[str, set[str]] = {}
    for action in ("set", "add"):
        fields = response.get(action)
        if isinstance(fields, dict):
            for name, values in fields.items():
                if isinstance(values, list):
                    headers.setdefault(name.casefold(), set()).update(
                        value.strip() for value in values if isinstance(value, str)
                    )
    return "*" in headers.get("access-control-allow-origin", ()) and "true" in headers.get(
        "access-control-allow-credentials", (),
    )


def _shadowed(routes: list) -> bool:
    """True if a later route is unreachable: an earlier route with the same matchers (or none)
    ends the request (terminal or responder) or shares the later route's `group`."""
    from caddy_mcp.trace import _responds  # trace imports client, which imports this module

    earlier = []  # (match key or None for catch-all, stops, group)
    for route in routes:
        if not isinstance(route, dict):
            continue
        match = [m for m in route.get("match") or [] if m]
        key = json.dumps(match, sort_keys=True) if match else None
        group = route.get("group")
        for prior_key, stops, prior_group in earlier:
            if (prior_key is None or prior_key == key) and (stops or (group is not None and group == prior_group)):
                return True
        handlers = [h for h in route.get("handle") or [] if isinstance(h, dict)]
        earlier.append((key, bool(route.get("terminal")) or any(map(_responds, handlers)), group))
    return False


def policy_findings(value: object) -> list[dict[str, str]]:
    """Scan a complete config for advisory policy findings."""
    config = value if isinstance(value, dict) else {}
    admin = config.get("admin")
    found = set()
    if isinstance(admin, dict) and admin.get("disabled") is not True:
        listen = admin.get("listen")
        if isinstance(listen, str) and listen:
            network, slash, address = listen.partition("/")
            if not slash:
                network, address = "", network
            if network.strip().lower() in {"", "tcp", "tcp4", "tcp6"}:
                host = address
                if address.startswith("["):
                    host = address.partition("]")[0].removeprefix("[")
                elif address.count(":") == 1:
                    host = address.partition(":")[0]
                ip = _ip(host)
                if not host or (ip is not None and ip.is_unspecified):
                    found.add("CADDY001")
                elif host.lower().rstrip(".") != "localhost" and (ip is None or not ip.is_loopback):
                    found.add("CADDY005")
    apps = config.get("apps")
    if isinstance(apps, dict):
        http = apps.get("http")
        if isinstance(http, dict):
            servers = http.get("servers")
            if isinstance(servers, dict):
                https_port = http.get("https_port", 443)
                https_suffix = f":{https_port}" if type(https_port) is int and 1 <= https_port <= 65535 else None
                for server in servers.values():
                    if not isinstance(server, dict):
                        continue
                    listeners = server.get("listen")
                    https = bool(server.get("tls_connection_policies")) or (
                        https_suffix is not None and isinstance(listeners, list) and any(
                            isinstance(address, str) and address.endswith(https_suffix) for address in listeners
                        )
                    )
                    if https and not any(map(_has_hsts, _objects(server.get("routes")))):
                        found.add("CADDY007")
        tls = apps.get("tls")
        if isinstance(tls, dict):
            automation = tls.get("automation")
            if isinstance(automation, dict):
                for policy in _objects(automation.get("policies")):
                    subjects, issuers = policy.get("subjects"), policy.get("issuers")
                    if isinstance(subjects, list) and any(map(_public_name, subjects)) and isinstance(issuers, list):
                        if any(isinstance(issuer, dict) and issuer.get("module") == "internal" for issuer in issuers):
                            found.add("CADDY006")
    for node in _objects(apps):
        if node.get("handler") == "reverse_proxy":
            transport = node.get("transport")
            tls = transport.get("tls") if isinstance(transport, dict) else None
            if isinstance(tls, dict) and tls.get("insecure_skip_verify") is True:
                found.add("CADDY002")
            upstreams = node.get("upstreams")
            if (transport is None or (isinstance(transport, dict) and transport.get("protocol") == "http" and tls is None)):
                if isinstance(upstreams, list) and any(map(_public_dial, upstreams)):
                    found.add("CADDY008")
        if node.get("handler") == "file_server":
            if isinstance(node.get("browse"), dict):
                found.add("CADDY003")
            hide = node.get("hide")
            if not isinstance(hide, list) or ".*" not in hide:
                found.add("CADDY009")
        if isinstance(node.get("routes"), list) and _shadowed(node["routes"]):
            found.add("CADDY011")
        proxies = node.get("trusted_proxies")
        if isinstance(proxies, dict) and proxies.get("source") == "static":
            proxies = proxies.get("ranges")
        elif node.get("handler") != "reverse_proxy":
            proxies = None
        if isinstance(proxies, list) and any(map(_all_addresses, proxies)):
            found.add("CADDY004")
        if _wildcard_credentialed_cors(node):
            found.add("CADDY010")
    return [{"rule_id": rule, "message": message} for rule, message in RULES.items() if rule in found]


def _caddyfile_lines(source: str) -> dict[str, int]:
    # Mask comments and quoted tokens while preserving source line numbers.
    masked = re.sub(
        r'"(?:[^"\\]|\\[\s\S])*"|`[^`]*`|#[^\n]*',
        lambda match: re.sub(r"[^\n]", " " if match[0].startswith("#") else "~", match[0]),
        source,
    )
    if any(token in masked for token in ("<<", "\\", "{$")) or re.search(r"\bimport\b", masked):
        return {}
    # shortcut: map unique literal directives, add source-aware adaptation for more rules or imports.
    lines = {}
    browse = []
    file_server_block = False
    for number, line in enumerate(masked.split("\n"), 1):
        tokens = line.split()
        if not tokens:
            continue
        if tokens[0] == "file_server":
            if "browse" in tokens[1:]:
                browse.append(number)
            file_server_block = tokens[-1] == "{"
        elif file_server_block:
            if tokens[0] == "browse":
                browse.append(number)
            if "}" in tokens or "{" in tokens:
                file_server_block = False
    if len(browse) == 1:
        lines["CADDY003"] = browse[0]
    if not re.search(r"^[ \t]*(?:local_certs|issuer|cert_issuer)\b", masked, re.MULTILINE):
        tls = list(re.finditer(r"^[ \t]*tls[ \t]+internal[ \t]*$", masked, re.MULTILINE))
        if len(tls) == 1:
            lines["CADDY006"] = masked.count("\n", 0, tls[0].start()) + 1
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="Caddy JSON file, relative to the repository root for GitHub uploads")
    parser.add_argument("--caddyfile-stdin", action="store_true", help="Adapt a Caddyfile from stdin; config is its SARIF source path")
    parser.add_argument("--fail-on-findings", action="store_true", help="Exit 1 when checks report findings")
    args = parser.parse_args()
    lines = {}
    try:
        if args.caddyfile_stdin:
            data = sys.stdin.buffer.read(MAX_CONFIG_BYTES + 1)
        else:
            with args.config.open("rb") as source:
                data = source.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise ValueError("Config exceeds the 1 MiB input limit")
        if args.caddyfile_stdin:
            caddyfile = data.decode("utf-8")
            adapted = adapt_caddyfile(caddyfile, strict_imports=True)
            if adapted.get("unmatched_import"):
                parser.error("Caddyfile import glob matched no files. Supply a standalone Caddyfile.")
            if not adapted["ok"]:
                parser.error("Caddyfile adaptation failed")
            config = adapted["config"]
            lines = _caddyfile_lines(caddyfile)
        else:
            config = validate_json_object(json.loads(data))
        bounded_json(config)
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, (UnicodeError, json.JSONDecodeError, RecursionError)):
            parser.error("Invalid UTF-8 or invalid or deeply nested JSON")
        parser.error(str(exc))

    uri = args.config.as_uri() if args.config.is_absolute() else quote(args.config.as_posix())
    results = []
    for finding in policy_findings(config):
        rule = finding["rule_id"]
        location = {"artifactLocation": {"uri": uri}}
        if rule in lines:
            location["region"] = {"startLine": lines[rule]}
        results.append({
            "ruleId": rule, "level": "warning", "message": {"text": finding["message"]},
            "locations": [{"physicalLocation": location}],
        })
    driver = {
        "name": "caddy-policy-scan",
        "rules": [{"id": rule, "shortDescription": {"text": message}} for rule, message in RULES.items()],
    }
    print(json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": driver}, "results": results}]}, indent=2))
    if results and args.fail_on_findings:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
