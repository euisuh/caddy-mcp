"""Offline route tracer: which routes and handlers would Caddy run for a request?

Supports host, path, method, header, remote_ip and not matchers plus subroute
nesting and terminal routes. Anything else is reported in `unsupported` and the
trace is marked incomplete rather than guessed.
"""
from __future__ import annotations

import re
from ipaddress import ip_address, ip_network
from typing import Any
from urllib.parse import unquote, urlsplit

from caddy_mcp.client import CaddyAPIError

SUPPORTED = {"host", "path", "method", "header", "remote_ip", "not"}
EFFECT_HANDLERS = {"rewrite", "vars", "map"}  # change later matching; not simulated
# Handlers that write the response and never call the next handler.
RESPONDERS = {"reverse_proxy", "static_response", "file_server", "error", "redir", "metrics", "acme_server"}  # file_server: unless pass_thru
# Handlers known to call the next handler. Anything else marks the trace incomplete.
PASSTHROUGH = {"headers", "encode", "templates", "request_body", "push", "tracing", "log_append", "intercept", "subroute", "invoke"}
_DEPTH = 32


def _glob(pattern: str, value: str, sep: str = "", globs: bool = False) -> bool:
    """`*` stops at `sep`; with `globs`, also Go path.Match `?` and `[...]`."""
    star = "[^%s]*" % re.escape(sep) if sep else ".*"
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "*":
            out.append(star)
        elif globs and ch == "?":
            out.append("[^%s]" % re.escape(sep) if sep else ".")
        elif globs and ch == "[" and (end := pattern.find("]", i + 2)) != -1:
            body = pattern[i + 1:end]
            out.append("[" + ("^" if body[0] == "^" else "") + re.sub(r"([\\\[\]])", r"\\\1", body.removeprefix("^")) + "]")
            i = end
        else:
            out.append(re.escape(ch))
        i += 1
    return re.fullmatch("".join(out), value, re.S) is not None


def _match_host(patterns: list, req: dict) -> bool:
    host = req["host"].lower()
    return any(isinstance(p, str) and _glob(p.lower(), host, ".") for p in patterns)


def _match_path(patterns: list, req: dict) -> bool:
    path = req["path"].lower()
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        pattern = pattern.lower()
        if len(pattern) > 2 and pattern.startswith("*") and pattern.endswith("*") and pattern.count("*") == 2:
            if pattern[1:-1] in path:
                return True
        elif pattern.count("*") == 1 and pattern.endswith("*"):  # Caddy: plain HasPrefix, no glob chars
            if path.startswith(pattern[:-1]):
                return True
        elif pattern.count("*") == 1 and pattern.startswith("*"):
            if path.endswith(pattern[1:]):
                return True
        elif _glob(pattern, path, "/", globs=True):
            return True
    return False


def _match_method(methods: list, req: dict) -> bool:
    return req["method"] in methods


def _match_header(fields: dict, req: dict) -> bool:
    for name, wanted in fields.items():
        values = req["headers"].get(name.lower())
        if wanted is None:  # null: header must be absent
            ok = values is None
        elif wanted == []:  # empty list: header must exist
            ok = values is not None
        else:
            ok = values is not None and any(_glob(w, v) for w in wanted for v in values)
        if not ok:
            return False
    return True


def _match_remote_ip(spec: dict, req: dict) -> bool:
    if not req["remote_ip"]:
        return False
    ip = ip_address(req["remote_ip"])
    for cidr in spec.get("ranges") or []:
        try:
            if ip in ip_network(cidr, strict=False):
                return True
        except ValueError:
            continue
    return False


def _match_set(matchers: dict, req: dict, unsupported: set) -> bool:
    ok = True
    for name, spec in matchers.items():
        if name not in SUPPORTED:
            continue
        if ok and name == "remote_ip" and not req["remote_ip"]:
            unsupported.add("remote_ip (not supplied)")
        elif ok and name == "header" and not req["headers"]:
            unsupported.add("header (not supplied)")
        if name == "not":
            ok = ok and not any(_match_set(s, req, unsupported) for s in spec or [] if isinstance(s, dict))
        else:
            fn = {"host": _match_host, "path": _match_path, "method": _match_method,
                  "header": _match_header, "remote_ip": _match_remote_ip}[name]
            ok = ok and bool(fn(spec or ([] if name != "header" else {}), req))
    if ok:  # unsupported matchers only matter if every supported one matched
        for name in matchers:
            if name not in SUPPORTED:
                unsupported.add(name)
                ok = False
    return ok


def _summary(handler: dict) -> dict[str, Any]:
    out = {"handler": handler.get("handler")}
    for key in ("upstreams", "status_code", "uri", "headers", "root"):
        if key in handler:
            out[key] = handler[key]
    return out


def _responds(handler: dict) -> bool:
    name = handler.get("handler")
    return name in RESPONDERS and not (name == "file_server" and handler.get("pass_thru"))


def _walk(routes: list, req: dict, state: dict, chain: list, depth: int) -> bool:
    """True once the request is finished: a handler wrote the response or a `terminal`
    route matched (at any depth, Caddy ends the whole request)."""
    if depth > _DEPTH:
        state["complete"] = False
        return True
    seen_groups: set = set()
    for index, route in enumerate(routes):
        if not isinstance(route, dict):
            continue
        group = route.get("group")
        if group is not None and group in seen_groups:
            continue
        sets = [s for s in route.get("match") or [] if isinstance(s, dict)]
        if sets and not any(_match_set(s, req, state["unsupported"]) for s in sets):
            continue
        if group is not None:
            seen_groups.add(group)
        here = [*chain, index]
        state["matched_routes"].append(here)
        for handler in route.get("handle") or []:
            if not isinstance(handler, dict):
                continue
            name = handler.get("handler")
            state["handlers"].append({"route": here, **_summary(handler)})
            if name in EFFECT_HANDLERS or name not in RESPONDERS | PASSTHROUGH:
                state["complete"] = False
            if name == "subroute" and _walk(handler.get("routes") or [], req, state, here, depth + 1):
                return True
            if name == "invoke":
                named = state["named_routes"].get(handler.get("name"))
                if not isinstance(named, dict):
                    state["complete"] = False
                elif _walk([{**named, "match": None}], req, state, here, depth + 1):
                    return True
            if name == "reverse_proxy":
                state["upstreams"] = handler.get("upstreams", [])
            if _responds(handler):
                return True
        if route.get("terminal"):
            return True
    return False


def trace_request(
    config: dict, host: str, path: str, method: str = "GET",
    headers: dict[str, str | list[str]] | None = None, remote_ip: str | None = None, server: str | None = None,
) -> dict[str, Any]:
    if remote_ip:
        ip_address(remote_ip)  # ValueError on bad input
    req = {
        "host": urlsplit("//" + host).hostname or host,
        "path": unquote(urlsplit("//h" + (path if path.startswith("/") else "/" + path)).path) or "/", "method": method.upper(),
        "headers": {k.lower(): [v] if isinstance(v, str) else list(v) for k, v in (headers or {}).items()},
        "remote_ip": remote_ip,
    }
    servers = ((config.get("apps") or {}).get("http") or {}).get("servers")
    if servers is None:
        servers = {}
    if not isinstance(servers, dict) or any(not isinstance(v, dict) for v in servers.values()):
        raise CaddyAPIError("GET", "/config/", 200, "Unexpected server shape in config.")
    if server is not None and server not in servers:
        raise ValueError(f"Unknown server {server!r}; known: {sorted(servers)}")
    results = []
    for name, srv in servers.items():
        if server is not None and name != server:
            continue
        state = {"matched_routes": [], "handlers": [], "upstreams": None, "unsupported": set(), "complete": True,
                 "named_routes": srv.get("named_routes") or {}}
        _walk(srv.get("routes") or [], req, state, [], 0)
        results.append({
            "server": name, "listen": srv.get("listen", []), "matched_routes": state["matched_routes"],
            "handlers": state["handlers"], "upstreams": state["upstreams"],
            "complete": state["complete"] and not state["unsupported"],
            "unsupported": sorted(state["unsupported"]),
        })
    return {"request": {**req, "headers": req["headers"]}, "servers": results}
