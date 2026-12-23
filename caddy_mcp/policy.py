"""Offline Caddy JSON policy checks with SARIF output."""

import argparse
import json
from ipaddress import ip_address
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

from caddy_mcp.validation import MAX_CONFIG_BYTES, bounded_json, validate_json_object

RULES = {
    "CADDY001": "The admin endpoint listens on all interfaces.",
    "CADDY002": "A reverse proxy disables upstream TLS certificate verification.",
    "CADDY003": "A file server enables directory browsing.",
    "CADDY004": "An HTTP server trusts all proxies for an IP family.",
}


def _objects(value: object) -> Iterator[dict]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _objects(child)


def _wildcard_listener(listen: str) -> bool:
    network, _, address = listen.rpartition("/")
    host, separator, _ = address.rpartition(":")
    if network not in {"", "tcp", "tcp4", "tcp6"} or not separator:
        return False
    if not host:
        return True
    try:
        return ip_address(host.removeprefix("[").removesuffix("]")).is_unspecified
    except ValueError:
        return False


def policy_findings(value: object, *, path: str = "") -> list[dict[str, str]]:
    """Scan a config or a patch value for advisory policy findings."""
    config = value if not path and isinstance(value, dict) else {}
    admin = value if path == "admin" else config.get("admin")
    found = set()
    if isinstance(admin, dict) and admin.get("disabled") is not True:
        listen = admin.get("listen")
        if isinstance(listen, str) and _wildcard_listener(listen):
            found.add("CADDY001")
    apps = value if path == "apps" or path.startswith("apps/") else config.get("apps")
    for node in _objects(apps):
        if node.get("handler") == "reverse_proxy":
            transport = node.get("transport")
            tls = transport.get("tls") if isinstance(transport, dict) else None
            if isinstance(tls, dict) and tls.get("insecure_skip_verify") is True:
                found.add("CADDY002")
        if node.get("handler") == "file_server" and isinstance(node.get("browse"), dict):
            found.add("CADDY003")
        proxies = node.get("trusted_proxies")
        if isinstance(proxies, dict) and proxies.get("source") == "static":
            ranges = proxies.get("ranges")
            if isinstance(ranges, list) and any(item in ("0.0.0.0/0", "::/0") for item in ranges):
                found.add("CADDY004")
    return [{"rule_id": rule, "message": message} for rule, message in RULES.items() if rule in found]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path, help="Caddy JSON file, relative to the repository root for GitHub uploads")
    parser.add_argument("--fail-on-findings", action="store_true", help="Exit 1 when checks report findings")
    args = parser.parse_args()
    try:
        with args.config.open("rb") as source:
            data = source.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise ValueError("Config exceeds the 1 MiB input limit")
        config = validate_json_object(json.loads(data))
        bounded_json(config)
    except (OSError, ValueError, RecursionError) as exc:
        if isinstance(exc, (UnicodeError, json.JSONDecodeError, RecursionError)):
            parser.error("Invalid or deeply nested JSON")
        parser.error(str(exc))

    uri = args.config.as_uri() if args.config.is_absolute() else quote(args.config.as_posix())
    results = [
        {
            "ruleId": finding["rule_id"], "level": "warning", "message": {"text": finding["message"]},
            "locations": [{"physicalLocation": {"artifactLocation": {"uri": uri}}}],
        }
        for finding in policy_findings(config)
    ]
    driver = {
        "name": "caddy-policy-scan",
        "rules": [{"id": rule, "shortDescription": {"text": message}} for rule, message in RULES.items()],
    }
    print(json.dumps({"version": "2.1.0", "runs": [{"tool": {"driver": driver}, "results": results}]}, indent=2))
    if results and args.fail_on_findings:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
