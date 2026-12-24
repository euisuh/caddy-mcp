from __future__ import annotations

import json
from itertools import chain, islice
from typing import Any, Iterator, Literal
from urllib.parse import unquote

import httpx

from caddy_mcp.caddyfile import local_validation_enabled, validate_json_config
from caddy_mcp.policy import policy_findings
from caddy_mcp.validation import (
    JSONSizeError,
    MAX_PREVIEW_BYTES,
    bounded_json,
    normalize_admin_url,
    normalize_config_path,
    redact,
    redact_diagnostics,
    reject_redaction_markers,
    secret_path,
    validate_json_object,
)

ConfigMethod = Literal["PATCH", "PUT", "POST", "DELETE"]
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
ADMIN_CHANGE_WARNING = "This change can disconnect the Caddy admin API. Applying it requires allow_admin_change=True."


class CaddyAPIError(RuntimeError):
    """Actionable error from the Caddy admin API."""

    def __init__(self, method: str, path: str, status_code: int, detail: str = "", *, outcome_unknown: bool = False) -> None:
        outcome = "was unreachable" if status_code == 0 else f"failed with {status_code}"
        message = f"Caddy admin API {method} {path} {outcome}."
        if outcome_unknown:
            message = f"Caddy admin API {method} {path}: Outcome unknown; re-read config before retrying."
        super().__init__(message + (f" {detail}" if detail else ""))
        self.method = method
        self.path = path
        self.status_code = status_code
        self.outcome_unknown = outcome_unknown


class CaddyAdminClient:
    def __init__(self, admin_url: str | None = None, timeout: float = 10.0, *, expose_secrets: bool = False) -> None:
        self.admin_url = normalize_admin_url(admin_url)
        self.expose_secrets = expose_secrets
        socket_path = self.admin_url.removeprefix("unix/") if self.admin_url.startswith("unix/") else None
        self._http = httpx.Client(
            base_url="http://localhost" if socket_path else self.admin_url,
            transport=httpx.HTTPTransport(uds=socket_path) if socket_path else None,
            timeout=timeout, trust_env=False, headers={"Accept-Encoding": "identity"},
        )

    def close(self) -> None:
        self._http.close()

    def _request(
        self, method: str, path: str, *, with_etag: bool = False, allow_text: bool = False, **kwargs: Any
    ) -> Any:
        try:
            with self._http.stream(method, path, **kwargs) as response:
                unknown = method != "GET"
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise CaddyAPIError(method, path, response.status_code, "Unexpected compressed response.", outcome_unknown=unknown)
                content = bytearray()
                for chunk in response.iter_bytes(chunk_size=64 * 1024):
                    if len(content) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise CaddyAPIError(method, path, response.status_code, "Response exceeded the admin API size limit.", outcome_unknown=unknown)
                    content.extend(chunk)
                response = httpx.Response(response.status_code, headers=response.headers, content=bytes(content))
        except httpx.HTTPError as exc:
            outcome_unknown = method != "GET" and not isinstance(exc, httpx.ConnectError)
            raise CaddyAPIError(method, path, 0, outcome_unknown=outcome_unknown) from None
        if not response.is_success:
            detail = "Response body redacted." if response.content else ""
            if response.status_code == 412:
                detail = "Config changed since read. Fetch it again before retrying."
            elif response.is_client_error or response.is_server_error:
                try:
                    error = response.json()
                except (ValueError, RecursionError):
                    error = None
                if isinstance(error, dict) and isinstance(error.get("error"), str):
                    detail = self._visible(error["error"][:500])
            raise CaddyAPIError(method, path, response.status_code, detail)
        if not response.content and method != "GET":
            return {"ok": True}
        try:
            body = response.json()
        except (ValueError, RecursionError):
            if allow_text and response.headers.get("content-type", "").split(";")[0] == "text/plain":
                return {"ok": True, "body": self._visible(response.text)}
            raise CaddyAPIError(method, path, response.status_code, "Expected JSON response.", outcome_unknown=method != "GET") from None
        if method != "GET" and (
            not isinstance(body, dict) or len(body) != 1 or body.get("ok") is not True
        ):
            raise CaddyAPIError(method, path, response.status_code, "Unexpected mutation response.", outcome_unknown=True)
        return {"config": body, "etag": response.headers.get("etag")} if with_etag else body

    def get_config(self, path: str | None = None) -> dict[str, Any]:
        clean = normalize_config_path(path)
        current = self._request("GET", f"/config/{clean}", with_etag=True)
        current["config"] = self._visible(current["config"], list(map(unquote, clean.split("/"))))
        return current

    def _visible(self, value: Any, parts: list[str] | None = None) -> Any:
        return value if self.expose_secrets else redact(value, sensitive=secret_path(parts or []))

    def _root_config(self) -> tuple[dict, str | None]:
        current = self._request("GET", "/config/", with_etag=True)
        before = current["config"]
        if before is None:
            before = {}
        if not isinstance(before, dict):
            raise CaddyAPIError("GET", "/config/", 200, "Expected a config object or null.")
        return before, current["etag"]

    def explain(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        """Trace a request against the live config; redacted and size-bounded."""
        from caddy_mcp.trace import trace_request  # trace imports this module

        result = self._visible(trace_request(self._root_config()[0], *args, **kwargs))
        bounded_json(result, limit=MAX_PREVIEW_BYTES)
        return result

    def diff_config(self, config: dict) -> dict[str, Any]:
        """Compare a candidate JSON config to the active config without applying it."""
        bounded_json(validate_json_object(config, "config"))
        before, etag = self._root_config()
        bounded_json(before, limit=MAX_RESPONSE_BYTES)
        limit = MAX_PREVIEW_BYTES - len(bounded_json({"etag": etag}).encode("utf-8"))
        result = {"etag": etag, **_config_diff(self._visible(before), self._visible(config), limit=limit)}
        bounded_json(result, limit=MAX_PREVIEW_BYTES)
        return result

    def load_config(
        self, config: dict, dry_run: bool = True, if_match: str | None = None, allow_admin_change: bool = False,
    ) -> Any:
        payload = bounded_json(validate_json_object(config, "config"))
        reject_redaction_markers(payload)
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
            findings = policy_findings(config)
            existing = policy_findings(before)
            new_findings = [finding for finding in findings if finding not in existing]
            result = {
                "dry_run": True, "method": "POST", "path": path, "config": self._visible(config),
                "etag": etag, "validation": validation if self.expose_secrets else redact_diagnostics(validation),
                "warnings": warnings,
                "policy_findings": findings, "new_findings": new_findings,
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
        reject_redaction_markers(payload)
        if len(path) > 4096:
            raise ValueError("Config path exceeds the 4096-character limit")
        clean = normalize_config_path(path)
        api_path = f"/config/{clean}"
        segments = clean.split("/") if clean else []
        parts = list(map(unquote, segments))
        append_many = parts[-1:] == ["..."]
        if append_many and (method != "POST" or not isinstance(value, list) or len(parts) == 1):
            raise ValueError("A trailing ... requires POST with an array value and an array target.")
        # Numeric object keys also use the broader scope because they can become array indices.
        array_scope = next((
            f"/config/{'/'.join(segments[:index])}"
            for index, segment in enumerate(parts)
            if segment.isascii() and segment.isdecimal()
        ), None)
        root_key = unquote(clean.partition("/")[0]).casefold()
        warnings = [ADMIN_CHANGE_WARNING] if root_key in {"", "admin", "..."} else []
        if warnings and not dry_run and not allow_admin_change:
            raise ValueError(ADMIN_CHANGE_WARNING)
        if if_match and not dry_run:
            if append_many and not if_match.startswith('"/config/ '):
                raise ValueError("Bulk append requires a root ETag.")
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
        root, etag = self._root_config()
        if if_match and not dry_run:
            current_tag = etag
            if scope != "/config":
                scoped_path = "/".join(segments[:scope.count("/") - 1])
                scoped = self._request("GET", f"/config/{scoped_path}", with_etag=True)
                current_tag = scoped["etag"]
            if if_match != current_tag:
                raise CaddyAPIError(method, api_path, 412, "Config changed since read. Fetch it again before retrying.")
        if dry_run:
            bounded_json(root, limit=MAX_RESPONSE_BYTES)
        existing = policy_findings(root) if dry_run else []
        before, after, candidate = _preview_patch(root, parts, value, method, api_path)
        bounded_json(candidate, limit=MAX_RESPONSE_BYTES)
        if dry_run:
            findings = [finding for finding in policy_findings(candidate) if finding not in existing]
            result = {
                "dry_run": True, "method": method, "path": api_path, "value": self._visible(value, parts),
                "before": self._visible(before, parts), "after": self._visible(after, parts),
                "etag": etag, "warnings": warnings, "policy_findings": findings, "new_findings": findings,
            }
            bounded_json(result, limit=MAX_PREVIEW_BYTES)
            return result
        if not etag:
            raise ValueError("Caddy must supply a root ETag to guard the validated patch.")
        # Guard the whole snapshot used for validation, even if the caller used a narrower ETag.
        headers = {"If-Match": etag}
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
        return self._visible(result)

    def reverse_proxy_upstreams(self) -> list[dict[str, Any]]:
        config = self.get_config()["config"]
        results: list[dict[str, Any]] = []
        remaining = MAX_PREVIEW_BYTES - 2
        servers = {}
        if isinstance(config, dict):
            servers = ((config.get("apps") or {}).get("http") or {}).get("servers") or {}
        for server_name, server in servers.items():
            if not isinstance(server, dict):
                raise CaddyAPIError("GET", "/config/", 200, "Unexpected server shape in config.")
            errors = server.get("errors") or {}
            collections = chain(
                ((route, index, {}) for index, route in enumerate(server.get("routes") or [])),
                ((route, index, {"source": "errors"}) for index, route in enumerate(errors.get("routes") or [])),
                ((route, None, {"source": "named_routes", "route_name": name})
                 for name, route in (server.get("named_routes") or {}).items()),
            )
            for route, route_idx, source in collections:
                if not isinstance(route, dict):
                    raise CaddyAPIError("GET", "/config/", 200, "Unexpected route shape in config.")
                for handler, hosts in _walk_handlers(route):
                    entry = {
                        "server": server_name, "route_index": route_idx,
                        "hosts": hosts, "upstreams": handler.get("upstreams", []),
                    }
                    if source:
                        entry.update(source)
                    if "dynamic_upstreams" in handler:
                        entry["dynamic_upstreams"] = handler["dynamic_upstreams"]
                    remaining -= 2 if results else 0
                    try:
                        if remaining <= 0:
                            raise ValueError("Inventory budget exhausted")
                        remaining -= len(bounded_json(entry, limit=remaining).encode("utf-8"))
                    except ValueError as exc:
                        raise CaddyAPIError("GET", "/config/", 200, "Proxy inventory exceeded its output limits.") from exc
                    results.append(entry)
        return results


def _preview_patch(
    root: dict, parts: list[str], value: Any, method: ConfigMethod, api_path: str,
) -> tuple[Any, Any, Any]:
    """Apply Caddy's map and array mutation semantics to the fetched snapshot."""
    if not parts:
        if method == "PUT":
            raise CaddyAPIError(method, api_path, 409, "Path already exists; use PATCH to replace it.")
        after = None if method == "DELETE" else value
        return root, after, after

    append_many = parts[-1] == "..."
    target = parts[:-1] if append_many else parts
    parent: Any = root
    owner: Any = None
    key = target[-1]
    for part in target[:-1]:
        owner = parent
        if isinstance(owner, dict):
            if method == "PUT" and owner.get(part) is None:
                owner[part] = {}
            parent = owner.get(part)
        elif isinstance(owner, list):
            parent = owner[_array_index(part, len(owner), method, api_path)]
        else:
            raise CaddyAPIError(method, api_path, 404, "Path does not exist.")
    if isinstance(parent, list):
        before = parent
        if append_many:
            raise ValueError("Bulk append requires an array target stored in an object.")
        if not isinstance(owner, dict):
            raise CaddyAPIError(method, api_path, 404, "Array target must be an object property.")
        if method == "POST":
            after = [*before, value]
        else:
            index = _array_index(key, len(before) + (method == "PUT"), method, api_path)
            if method == "PATCH":
                previous = parent[index]
                parent[index] = value
                return previous, value, root
            after = before[:index] + ([value, *before[index:]] if method == "PUT" else before[index + 1:])
        owner[target[-2]] = after
    elif isinstance(parent, dict):
        before = parent.get(key)
        if append_many and not isinstance(before, list):
            raise ValueError("Bulk append requires an existing array and an array value")
        if method in {"PATCH", "DELETE"} and key not in parent:
            raise CaddyAPIError(method, api_path, 404, "Path does not exist; use POST/PUT.")
        if method == "PUT" and key in parent:
            raise CaddyAPIError(method, api_path, 409, "Path already exists; use PATCH to replace it.")
        if method == "DELETE":
            del parent[key]
            after = None
        else:
            after = value
            if method == "POST" and isinstance(before, list):
                after = before + (value if append_many else [value])
            parent[key] = after
    else:
        raise CaddyAPIError(method, api_path, 404, "Path does not exist.")
    return before, after, root


def _array_index(part: str, limit: int, method: str, path: str) -> int:
    index = int(part) if part.isascii() and part.isdecimal() else -1
    if not 0 <= index < limit or part != str(index):
        raise CaddyAPIError(method, path, 404, "Invalid array index.")
    return index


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


def _config_diff(before: dict, after: dict, *, limit: int | None = None) -> dict[str, Any]:
    operations = []
    remaining = (MAX_PREVIEW_BYTES if limit is None else limit) - len('{"patch": [], "truncated": false}')
    for index, operation in enumerate(islice(_diff(before, after), 201)):
        if index == 200:
            return {"patch": operations, "truncated": True}
        remaining -= 2 if operations else 0
        try:
            remaining -= len(bounded_json(operation, limit=max(remaining, 0)).encode("utf-8"))
        except JSONSizeError:
            return {"patch": operations, "truncated": True}
        operations.append(operation)
    return {"patch": operations, "truncated": False}


def diff_fleet(desired: dict, snapshots: dict[str, dict], *, expose_secrets: bool = False) -> dict[str, Any]:
    """Compare named snapshots with a shared desired config."""
    if not 1 <= len(snapshots) <= 16:
        raise ValueError("Provide 1 to 16 instance snapshots")
    bounded_json({"desired": desired, "snapshots": snapshots})
    if not expose_secrets:
        desired = redact(desired)
        snapshots = {name: redact(config) for name, config in snapshots.items()}
    skipped = {"patch": [], "truncated": True, "skipped": True}
    instances = dict.fromkeys(sorted(snapshots), skipped)
    drifted = [name for name in instances if next(_diff(snapshots[name], desired), None) is not None]
    result = {"instances": instances, "drifted": drifted}
    remaining = MAX_PREVIEW_BYTES - len(bounded_json(result, limit=MAX_PREVIEW_BYTES).encode("utf-8"))
    # Reserve space for every instance and the complete drift list before spending on patches.
    empty_report_size = len(bounded_json(skipped))
    for name in instances:
        report = _config_diff(snapshots[name], desired, limit=remaining + empty_report_size)
        instances[name] = report
        remaining += empty_report_size - len(bounded_json(report, limit=MAX_PREVIEW_BYTES).encode("utf-8"))
        if report["truncated"] and len(report["patch"]) < 200:
            break
    return result


def _pointer(parts: tuple[str, ...]) -> str:
    return "".join("/" + part.replace("~", "~0").replace("/", "~1") for part in parts)


def _diff(before: Any, after: Any, path: tuple[str, ...] = ()) -> Iterator[dict[str, Any]]:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in sorted(before.keys() | after.keys()):
            parts = (*path, key)
            if key not in after:
                yield {"op": "remove", "path": _pointer(parts)}
            elif key not in before:
                yield {"op": "add", "path": _pointer(parts), "value": after[key]}
            else:
                yield from _diff(before[key], after[key], parts)
    elif isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        for index, (old, new) in enumerate(zip(before, after)):
            yield from _diff(old, new, (*path, str(index)))
    elif type(before) is not type(after) or before != after:
        yield {"op": "replace", "path": _pointer(path), "value": after}
