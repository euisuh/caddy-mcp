from __future__ import annotations

import json
from itertools import islice
from typing import Any, Iterator, Literal
from urllib.parse import unquote

import httpx

from caddy_mcp.caddyfile import local_validation_enabled, validate_json_config
from caddy_mcp.policy import policy_findings
from caddy_mcp.validation import (
    MAX_PREVIEW_BYTES,
    bounded_json,
    normalize_admin_url,
    normalize_config_path,
    validate_json_object,
)

ConfigMethod = Literal["PATCH", "PUT", "POST", "DELETE"]
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
ADMIN_CHANGE_WARNING = "This change can disconnect the Caddy admin API. Applying it requires allow_admin_change=True."


class CaddyAPIError(RuntimeError):
    """Actionable error from the Caddy admin API."""

    def __init__(self, method: str, path: str, status_code: int, detail: str = "") -> None:
        outcome = "was unreachable" if status_code == 0 else f"failed with {status_code}"
        super().__init__(f"Caddy admin API {method} {path} {outcome}." + (f" {detail}" if detail else ""))
        self.method = method
        self.path = path
        self.status_code = status_code


class CaddyAdminClient:
    def __init__(self, admin_url: str | None = None, timeout: float = 10.0) -> None:
        self.admin_url = normalize_admin_url(admin_url)
        self._http = httpx.Client(
            base_url=self.admin_url, timeout=timeout, trust_env=False, headers={"Accept-Encoding": "identity"},
        )

    def close(self) -> None:
        self._http.close()

    def _request(
        self, method: str, path: str, *, with_etag: bool = False, allow_text: bool = False, **kwargs: Any
    ) -> Any:
        try:
            with self._http.stream(method, path, **kwargs) as response:
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise CaddyAPIError(method, path, response.status_code, "Unexpected compressed response.")
                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise CaddyAPIError(method, path, response.status_code, "Response exceeded the admin API size limit.")
                    content.extend(chunk)
                response = httpx.Response(response.status_code, headers=response.headers, content=bytes(content))
        except httpx.HTTPError:
            raise CaddyAPIError(method, path, 0) from None
        if not response.is_success:
            detail = "Response body redacted." if response.content else ""
            if response.status_code == 412:
                detail = "Config changed since read. Fetch it again before retrying."
            elif response.is_client_error or response.is_server_error:
                try:
                    error = response.json()
                except ValueError:
                    error = None
                if isinstance(error, dict) and isinstance(error.get("error"), str):
                    detail = error["error"][:500]
            raise CaddyAPIError(method, path, response.status_code, detail)
        if not response.content and method != "GET":
            return {"ok": True}
        try:
            body = response.json()
        except (ValueError, RecursionError):
            if allow_text and response.headers.get("content-type", "").split(";")[0] == "text/plain":
                return {"ok": True, "body": response.text}
            raise CaddyAPIError(method, path, response.status_code, "Expected JSON response.") from None
        if method != "GET" and body != {"ok": True}:
            raise CaddyAPIError(method, path, response.status_code, "Unexpected mutation response.")
        return {"config": body, "etag": response.headers.get("etag")} if with_etag else body

    def get_config(self, path: str | None = None) -> dict[str, Any]:
        clean = normalize_config_path(path)
        return self._request("GET", f"/config/{clean}", with_etag=True)

    def _root_config(self) -> tuple[dict, str | None]:
        current = self.get_config()
        before = current["config"]
        if before is None:
            before = {}
        if not isinstance(before, dict):
            raise CaddyAPIError("GET", "/config/", 200, "Expected a config object or null.")
        return before, current["etag"]

    def diff_config(self, config: dict) -> dict[str, Any]:
        """Compare a candidate JSON config to the active config without applying it."""
        bounded_json(validate_json_object(config, "config"))
        before, etag = self._root_config()
        bounded_json(before, limit=MAX_RESPONSE_BYTES)
        result = {"etag": etag, **_config_diff(before, config)}
        bounded_json(result, limit=MAX_PREVIEW_BYTES)
        return result

    def load_config(
        self, config: dict, dry_run: bool = True, if_match: str | None = None, allow_admin_change: bool = False,
    ) -> Any:
        payload = bounded_json(validate_json_object(config, "config"))
        if if_match is not None and not if_match.startswith('"/config/ '):
            raise ValueError("load_config requires the root ETag from get_config")
        path = "/config/" if if_match else "/load"
        if dry_run or not allow_admin_change:
            before, etag = self._root_config()
            bounded_json(before, limit=MAX_RESPONSE_BYTES)
            admin_before = {key: value for key, value in before.items() if key.casefold() == "admin"}
            admin_after = {key: value for key, value in config.items() if key.casefold() == "admin"}
            admin_changed = json.dumps(admin_before, sort_keys=True) != json.dumps(admin_after, sort_keys=True)
            warnings = [ADMIN_CHANGE_WARNING] if admin_changed else []
            if not dry_run:
                if if_match is not None and if_match != etag:
                    raise CaddyAPIError("POST", "/config/", 412, "Config changed since read. Fetch it again before retrying.")
                if warnings:
                    raise ValueError(ADMIN_CHANGE_WARNING)
                if not etag:
                    raise ValueError("Caddy must supply a root ETag to verify that the admin config is preserved.")
                path, if_match = "/config/", etag
        if dry_run:
            validation = (
                validate_json_config(payload) if local_validation_enabled()
                else {"valid": None, "stderr": "Enable CADDY_ENABLE_LOCAL_VALIDATION for trusted inputs."}
            )
            result = {
                "dry_run": True, "method": "POST", "path": path, "config": config,
                "etag": etag, "validation": validation, "warnings": warnings,
                "policy_findings": policy_findings(config),
                "changes": {
                    "added": sorted(config.keys() - before.keys()),
                    "removed": sorted(before.keys() - config.keys()),
                    "changed": sorted(key for key in before.keys() & config.keys() if next(_diff(before[key], config[key]), None)),
                },
            }
            bounded_json(result, limit=MAX_PREVIEW_BYTES)
            return result
        headers = {"If-Match": if_match} if if_match else {}
        headers["Content-Type"] = "application/json"
        return self._request("POST", path, content=payload.encode("utf-8"), headers=headers)

    def patch_config(
        self, path: str, value: Any, dry_run: bool = True,
        if_match: str | None = None, method: ConfigMethod = "PATCH", allow_admin_change: bool = False,
    ) -> Any:
        if method not in {"PATCH", "PUT", "POST", "DELETE"}:
            raise ValueError("Unsupported config mutation method")
        payload = bounded_json(value)
        if len(path) > 4096:
            raise ValueError("Config path exceeds the 4096-character limit")
        clean = normalize_config_path(path)
        api_path = f"/config/{clean}"
        segments = clean.split("/")
        # Numeric object keys also use the broader scope because they can become array indices.
        array_scope = next((
            f"/config/{'/'.join(segments[:index])}"
            for index, segment in enumerate(map(unquote, segments))
            if segment.isascii() and segment.isdecimal()
        ), None)
        root_key = unquote(clean.partition("/")[0]).casefold()
        warnings = [ADMIN_CHANGE_WARNING] if root_key in {"", "admin", "..."} else []
        if warnings and not dry_run and not allow_admin_change:
            raise ValueError(ADMIN_CHANGE_WARNING)
        if dry_run:
            snapshot = self._request("GET", array_scope, with_etag=True) if array_scope else None

            def read(subpath: str) -> dict[str, Any]:
                if snapshot is None:
                    return self.get_config(subpath)
                assert array_scope is not None
                relative = f"/config/{subpath}"[len(array_scope):].lstrip("/")
                data = snapshot["config"]
                for part in map(unquote, relative.split("/") if relative else ()):
                    if isinstance(data, dict):
                        data = data.get(part)
                    elif isinstance(data, list) and part.isascii() and part.isdecimal():
                        index = int(part)
                        if part != str(index) or index >= len(data):
                            raise CaddyAPIError(method, api_path, 404, "Invalid array index.")
                        data = data[index]
                    else:
                        raise CaddyAPIError(method, api_path, 404, "Path does not exist.")
                return {"config": data, "etag": snapshot["etag"]}

            parent, _, key = clean.rpartition("/")
            key = unquote(key)
            append_many = method == "POST" and key == "..."
            container = read(parent) if clean and method in {"PUT", "POST", "DELETE"} and not append_many else None
            contents = container["config"] if container else None
            if isinstance(contents, list) and method == "POST":
                current = container
                before = contents
                after = [*contents, value]
            elif isinstance(contents, list):
                index = int(key) if key.isascii() and key.isdecimal() else -1
                limit = len(contents) if method == "PUT" else len(contents) - 1
                if not 0 <= index <= limit or key != str(index):
                    raise CaddyAPIError(method, api_path, 404, "Invalid array index.")
                current = container
                before = contents
                after = contents[:index] + ([value, *contents[index:]] if method == "PUT" else contents[index + 1:])
            else:
                try:
                    current = read(parent if append_many else clean)
                except CaddyAPIError as exc:
                    if exc.status_code != 404:
                        raise
                    if method == "PATCH":
                        raise CaddyAPIError(method, api_path, 404, "Path does not exist; use POST/PUT.") from None
                    if method == "DELETE":
                        raise
                    current = {"config": None, "etag": None}
                before = current["config"]
                if clean and method == "PATCH" and before is None:
                    contents = read(parent)["config"]
                    if isinstance(contents, dict) and key not in contents:
                        raise CaddyAPIError(method, api_path, 404, "Path does not exist; use POST/PUT.")
                if isinstance(contents, dict) and method == "POST" and before is None:
                    current = container
                if isinstance(contents, dict) and method == "PUT":
                    if key in contents:
                        raise CaddyAPIError(method, api_path, 409, "Path already exists; use PATCH to replace it.")
                    current = container
                if isinstance(contents, dict) and method == "DELETE" and key not in contents:
                    raise CaddyAPIError(method, api_path, 404, "Path does not exist.")
                after = None if method == "DELETE" else value
                if append_many:
                    if not isinstance(before, list) or not isinstance(value, list):
                        raise ValueError("Bulk append requires an existing array and an array value")
                    after = before + value
                elif isinstance(before, list) and method == "POST":
                    after = [*before, value]
            result = {
                "dry_run": True, "method": method, "path": api_path, "value": value,
                "before": before, "after": after, "etag": (snapshot or current)["etag"], "warnings": warnings,
                "policy_findings": [] if method == "DELETE" else policy_findings(value, path=unquote(clean)),
            }
            bounded_json(result, limit=MAX_PREVIEW_BYTES)
            return result
        headers = {"If-Match": if_match} if if_match else {}
        if if_match:
            scope = if_match.removeprefix('"').partition(" ")[0].rstrip("/")
            target = unquote(api_path).rstrip("/")
            if not scope.startswith("/config") or (
                scope != target and not target.startswith(f"{scope}/")
            ):
                raise ValueError("if_match must cover the target config path.")
            key = target.rpartition("/")[2]
            # An index can identify an element even when the write changes its siblings.
            if scope == target and method in {"POST", "PUT", "DELETE"} and (
                key == "..." or (key.isascii() and key.isdecimal())
            ):
                raise ValueError("Array mutations require the parent or an ancestor ETag.")
            if array_scope is not None:
                required = unquote(array_scope).rstrip("/")
                if scope != required and not required.startswith(f"{scope}/"):
                    raise ValueError("Indexed mutations require the outermost array ETag or an ancestor ETag.")
        if method == "DELETE":
            return self._request(method, api_path, headers=headers)
        headers["Content-Type"] = "application/json"
        return self._request(method, api_path, content=payload.encode("utf-8"), headers=headers)

    def stop(self, dry_run: bool = True) -> Any:
        if dry_run:
            return {"dry_run": True, "method": "POST", "path": "/stop"}
        return self._request("POST", "/stop", allow_text=True)

    def upstream_health(self) -> list[dict[str, Any]]:
        """GET /reverse_proxy/upstreams: address, num_requests, fails per upstream."""
        result = self._request("GET", "/reverse_proxy/upstreams")
        if result is None:
            return []
        if not isinstance(result, list) or any(not isinstance(item, dict) for item in result):
            raise CaddyAPIError("GET", "/reverse_proxy/upstreams", 200, "Expected an upstream list or null.")
        return result

    def reverse_proxy_upstreams(self) -> list[dict[str, Any]]:
        config = self.get_config()["config"]
        results: list[dict[str, Any]] = []
        remaining = MAX_PREVIEW_BYTES - 2
        servers = {}
        if isinstance(config, dict):
            servers = ((config.get("apps") or {}).get("http") or {}).get("servers") or {}
        for server_name, server in servers.items():
            for route_idx, route in enumerate((server.get("routes") or [])):
                for handler, hosts in _walk_handlers(route):
                    entry = {
                        "server": server_name, "route_index": route_idx,
                        "hosts": hosts, "upstreams": handler.get("upstreams", []),
                    }
                    remaining -= 2 if results else 0
                    try:
                        if remaining <= 0:
                            raise ValueError("Inventory budget exhausted")
                        remaining -= len(bounded_json(entry, limit=remaining).encode("utf-8"))
                    except ValueError as exc:
                        raise CaddyAPIError("GET", "/config/", 200, "Proxy inventory exceeded its output limits.") from exc
                    results.append(entry)
        return results


def _walk_handlers(
    node: dict[str, Any], hosts: dict[str, None] | None = None,
) -> Iterator[tuple[dict[str, Any], list[str]]]:
    if hosts is None:
        hosts = {}
    added = dict.fromkeys(
        host for matcher in node.get("match") or [] for host in matcher.get("host") or [] if host not in hosts
    )
    hosts.update(added)
    for handler in node.get("handle") or []:
        if handler.get("handler") == "reverse_proxy":
            yield handler, list(hosts)
        for route in handler.get("routes") or []:
            yield from _walk_handlers(route, hosts)
        for response in handler.get("handle_response") or []:
            for route in response.get("routes") or []:
                yield from _walk_handlers(route, hosts)
    for route in node.get("routes") or []:
        yield from _walk_handlers(route, hosts)
    for host in added:
        del hosts[host]


def _config_diff(before: dict, after: dict, *, limit: int = MAX_PREVIEW_BYTES) -> dict[str, Any]:
    operations = []
    remaining = limit - len('{"patch": [], "truncated": false}')
    for index, operation in enumerate(islice(_diff(before, after), 201)):
        if index == 200:
            return {"patch": operations, "truncated": True}
        remaining -= 2 if operations else 0
        remaining -= len(bounded_json(operation, limit=remaining).encode("utf-8"))
        operations.append(operation)
    return {"patch": operations, "truncated": False}


def diff_fleet(desired: dict, snapshots: dict[str, dict]) -> dict[str, Any]:
    """Compare named snapshots with a shared desired config."""
    if not 1 <= len(snapshots) <= 16:
        raise ValueError("Provide 1 to 16 instance snapshots")
    bounded_json({"desired": desired, "snapshots": snapshots})
    instances = {}
    remaining = MAX_PREVIEW_BYTES
    for name, config in sorted(snapshots.items()):
        report = _config_diff(config, desired, limit=remaining)
        remaining -= len(bounded_json({name: report}, limit=remaining).encode("utf-8"))
        instances[name] = report
    result = {"instances": instances, "drifted": [name for name, report in instances.items() if report["patch"]]}
    bounded_json(result, limit=MAX_PREVIEW_BYTES)
    return result


def _diff(before: Any, after: Any, path: str = "") -> Iterator[dict[str, Any]]:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            pointer = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key not in after:
                yield {"op": "remove", "path": pointer}
            elif key not in before:
                yield {"op": "add", "path": pointer, "value": after[key]}
            else:
                yield from _diff(before[key], after[key], pointer)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (old, new) in enumerate(zip(before, after)):
            yield from _diff(old, new, f"{path}/{index}")
    elif type(before) is not type(after) or before != after:
        yield {"op": "replace", "path": path, "value": after}
