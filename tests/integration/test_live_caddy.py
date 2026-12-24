import json
import os
import shutil
import socket
import subprocess
import time
from copy import deepcopy
from pathlib import Path

import pytest

from caddy_mcp.caddyfile import adapt_caddyfile, validate_caddyfile
from caddy_mcp.client import CaddyAdminClient, CaddyAPIError, _preview_patch

if os.environ.get("CI", "").lower() in {"1", "true"} and shutil.which("caddy") is None:
    pytest.fail("CI requires Caddy for live integration tests", pytrace=False)

pytestmark = pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy is not installed")


@pytest.fixture
def live_caddy(tmp_path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config_path = tmp_path / "caddy.json"
    config_path.write_text(json.dumps({"admin": {"listen": f"127.0.0.1:{port}"}}))
    client = CaddyAdminClient(f"http://127.0.0.1:{port}", timeout=0.5)
    env = {
        **os.environ,
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
    }
    with (tmp_path / "caddy.log").open("w+") as log:
        process = subprocess.Popen(
            ["caddy", "run", "--config", str(config_path)],
            stdout=log,
            stderr=subprocess.STDOUT,
            env=env,
        )
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                try:
                    client.get_config()
                    break
                except CaddyAPIError:
                    time.sleep(0.1)
            else:
                pytest.fail("Caddy admin API did not become ready within 10 seconds")
            if process.poll() is not None:
                log.seek(0)
                pytest.fail(f"Caddy exited during startup: {log.read()}")
            yield client
        finally:
            client.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_get_config(live_caddy):
    config = live_caddy.get_config()
    assert isinstance(config, dict)
    assert "admin" in config["config"] and config["etag"]


@pytest.mark.parametrize(("method", "path", "value"), [
    (method, path, value)
    for method in ("PUT", "POST", "PATCH", "DELETE")
    for path, value in (
        ("logging/logs/default/level", "ERROR"),
        ("logging/logs/other/level", "ERROR"),
        ("logging/logs/default/exclude/0", "http.log.beta"),
        ("logging/logs/default/exclude/1", "http.log.beta"),
    )
] + [("POST", "logging/logs/default/exclude/...", ["http.log.beta"])])
def test_patch_preview_matches_live_caddy(live_caddy, method, path, value):
    root = live_caddy.get_config()["config"]
    root["logging"] = {"logs": {"default": {"level": "WARN", "exclude": ["http.log.alpha"]}}}
    live_caddy.load_config(root, dry_run=False)
    api_path = f"/config/{path}"
    args = {} if method == "DELETE" else {"json": value}
    try:
        live_caddy.patch_config(path, value, method=method)
    except (CaddyAPIError, ValueError):
        response = live_caddy._http.request(method, api_path, **args)
        assert not response.is_success, response.text
        assert live_caddy.get_config()["config"] == root
    else:
        _, _, candidate = _preview_patch(deepcopy(root), path.split("/"), value, method, api_path)
        response = live_caddy._http.request(method, api_path, **args)
        assert response.is_success, response.text
        assert live_caddy.get_config()["config"] == candidate


def test_load_config(live_caddy):
    config = live_caddy.get_config()["config"]
    config["logging"] = {"logs": {"default": {"level": "ERROR"}}}
    live_caddy.load_config(config, dry_run=False)
    assert live_caddy.get_config()["config"] == config


def test_load_config_dry_run(live_caddy, monkeypatch):
    monkeypatch.setenv("CADDY_ENABLE_LOCAL_VALIDATION", "1")
    before = live_caddy.get_config()
    config = {**before["config"], "logging": {"logs": {"default": {"level": "ERROR"}}}}
    result = live_caddy.load_config(config, dry_run=True)
    assert result["dry_run"] is True
    assert result["validation"]["valid"] is True, result
    assert result["changes"]["added"] == ["logging"]
    assert live_caddy.get_config() == before


def test_guarded_replacement_and_patch(live_caddy):
    original = live_caddy.get_config()
    config = {**original["config"], "logging": {"logs": {"default": {"level": "ERROR"}}}}
    assert live_caddy.load_config(config, dry_run=False, if_match=original["etag"]) == {"ok": True}
    with pytest.raises(CaddyAPIError, match="Config changed since read"):
        live_caddy.load_config(original["config"], dry_run=False, if_match=original["etag"])

    path = "logging/logs/default/level"
    preview = live_caddy.patch_config(path, "WARN")
    assert (preview["before"], preview["after"]) == ("ERROR", "WARN")
    live_caddy.patch_config(path, "WARN", dry_run=False, if_match=preview["etag"])
    assert live_caddy.get_config(path)["config"] == "WARN"
    with pytest.raises(CaddyAPIError, match="Config changed since read"):
        live_caddy.patch_config(path, "INFO", dry_run=False, if_match=preview["etag"])


def test_proxy_health_and_route_edits(live_caddy):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = live_caddy.get_config()["config"]
    upstream = "127.0.0.1:39081"
    route = {"handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": upstream}]}]}
    config["apps"] = {"http": {"servers": {"demo": {"listen": [f"127.0.0.1:{port}"], "routes": [route]}}}}
    live_caddy.load_config(config, dry_run=False)
    assert live_caddy.upstream_health() == [{"address": upstream, "num_requests": 0, "fails": 0}]

    path = "apps/http/servers/demo/routes"
    new_route = {"handle": [{"handler": "static_response", "body": "ok"}]}
    preview = live_caddy.patch_config(path, new_route, method="POST")
    assert preview["after"] == [route, new_route]
    live_caddy.patch_config(path, new_route, method="POST", dry_run=False, if_match=preview["etag"])
    assert live_caddy.get_config(path)["config"] == preview["after"]
    live_caddy.patch_config(f"{path}/1", None, method="DELETE", dry_run=False)
    assert live_caddy.get_config(path)["config"] == [route]

    indexed = live_caddy.patch_config(f"{path}/0", new_route, method="POST")
    assert indexed["after"] == [route, new_route]
    assert indexed["etag"] == live_caddy.get_config()["etag"]
    live_caddy.patch_config(f"{path}/0", new_route, method="POST", dry_run=False, if_match=indexed["etag"])
    assert live_caddy.get_config(path)["config"] == indexed["after"]

    element = live_caddy.get_config(f"{path}/0")
    parent = live_caddy.get_config(path)
    live_caddy.patch_config(f"{path}/1", {"handle": []}, dry_run=False)
    assert live_caddy.get_config(f"{path}/0") == element
    with pytest.raises(ValueError, match="parent or an ancestor ETag"):
        live_caddy.patch_config(f"{path}/0", new_route, method="POST", dry_run=False, if_match=element["etag"])
    with pytest.raises(CaddyAPIError, match="412.*Config changed"):
        live_caddy.patch_config(f"{path}/0", new_route, method="POST", dry_run=False, if_match=parent["etag"])
    assert live_caddy.get_config(path)["config"] == [route, {"handle": []}]


def test_nested_patch_rejects_concurrent_route_reorder(live_caddy):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    upstream = "127.0.0.1:39081"
    routes = [
        {"match": [{"host": [host]}], "handle": [
            {"handler": "reverse_proxy", "upstreams": [{"dial": upstream}]},
        ]}
        for host in ("a.example.test", "b.example.test")
    ]
    config = live_caddy.get_config()["config"]
    config["apps"] = {"http": {"servers": {"demo": {
        "listen": [f"127.0.0.1:{port}"], "routes": routes,
        # Host matchers otherwise trigger an automatic redirect listener on port 80.
        "automatic_https": {"disable": True},
    }}}}
    live_caddy.load_config(config, dry_run=False)
    array_path = "apps/http/servers/demo/routes"
    leaf_path = f"{array_path}/0/handle/0/upstreams/0/dial"
    leaf_tag = live_caddy.get_config(leaf_path)["etag"]
    preview = live_caddy.patch_config(leaf_path, "127.0.0.1:39082")
    assert preview["before"] == upstream
    assert preview["etag"] == live_caddy.get_config()["etag"]

    live_caddy.patch_config(array_path, routes[::-1], dry_run=False, if_match=preview["etag"])
    assert live_caddy.get_config(leaf_path)["etag"] == leaf_tag
    with pytest.raises(ValueError, match="outermost array ETag"):
        live_caddy.patch_config(leaf_path, preview["after"], dry_run=False, if_match=leaf_tag)
    with pytest.raises(CaddyAPIError, match="412.*Config changed"):
        live_caddy.patch_config(leaf_path, preview["after"], dry_run=False, if_match=preview["etag"])
    assert live_caddy.get_config(array_path)["config"] == routes[::-1]


def test_invalid_caddyfile_and_isolated_environment(monkeypatch):
    assert validate_caddyfile(":8080 {\n not_a_directive\n}")["valid"] is False
    monkeypatch.setenv("CADDY_TEST_SENTINEL", "test-only")
    result = adapt_caddyfile(':8080 {\n respond "start-{$CADDY_TEST_SENTINEL}-end"\n}')
    assert result["ok"], result
    assert "start--end" in json.dumps(result["config"])


def test_admin_lockout_guard(live_caddy):
    current = live_caddy.get_config()
    candidate = {"apps": {"nonexistent_module": {}}}
    assert live_caddy.load_config(candidate)["warnings"]
    with pytest.raises(ValueError, match="allow_admin_change"):
        live_caddy.load_config(candidate, dry_run=False, if_match=current["etag"])
    assert live_caddy.patch_config("admin/listen", None, method="DELETE")["warnings"]
    with pytest.raises(ValueError, match="allow_admin_change"):
        live_caddy.patch_config("admin/listen", None, method="DELETE", dry_run=False)
    assert live_caddy.get_config() == current


def test_dict_creation_and_null_patch(live_caddy):
    path = "logging"
    put = live_caddy.patch_config(path, None, method="PUT")
    live_caddy.patch_config(path, None, method="PUT", dry_run=False, if_match=put["etag"])
    patch = live_caddy.patch_config(path, {})
    assert patch["before"] is None and patch["etag"]
    live_caddy.patch_config(path, {}, dry_run=False, if_match=patch["etag"])
    post = live_caddy.patch_config("logging/logs", {}, method="POST")
    live_caddy.patch_config("logging/logs", {}, method="POST", dry_run=False, if_match=post["etag"])
    assert live_caddy.get_config(path)["config"] == {"logs": {}}


@pytest.mark.asyncio
async def test_readme_indexed_patch(live_caddy, monkeypatch):
    from fastmcp import Client

    from caddy_mcp.server import build_server

    monkeypatch.setenv("CADDY_ADMIN_URL", live_caddy.admin_url)
    monkeypatch.setenv("CADDY_READ_ONLY", "0")
    monkeypatch.setenv("CADDY_REQUIRE_ETAG", "1")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    config = live_caddy.get_config()["config"]
    config["apps"] = {"http": {"servers": {"demo": {
        "listen": [f"127.0.0.1:{port}"],
        "automatic_https": {"disable": True},
        "routes": [{
            "match": [{"host": ["app.home.lan"]}],
            "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "app:3000"}]}],
        }],
    }}}}
    live_caddy.load_config(config, dry_run=False)

    readme = (Path(__file__).resolve().parents[2] / "README.md").read_text()
    example = readme.split("## Example session", 1)[1].split("```text\n", 1)[1].split("```", 1)[0]
    preview_command, apply_command = [
        command for command in example.split("\n\n") if command.startswith("> patch_config(")
    ]
    invocation, output = preview_command.splitlines()
    preview_args = json.loads(invocation.removeprefix("> patch_config(").removesuffix(")"))
    expected = json.loads(output)
    invocation, output = apply_command.splitlines()
    apply_args = json.loads(invocation.removeprefix("> patch_config(").removesuffix(")"))
    assert apply_args == {**preview_args, "dry_run": False, "if_match": expected["etag"]}

    async with Client(build_server()) as mcp:
        preview = (await mcp.call_tool("patch_config", preview_args)).data
        scope = '"/config/ '
        assert expected["etag"].startswith(scope)
        assert preview["etag"].startswith(scope)
        assert preview == {**expected, "etag": preview["etag"]}
        applied = await mcp.call_tool("patch_config", {**apply_args, "if_match": preview["etag"]})
        assert applied.data == json.loads(output)
        assert live_caddy.get_config(preview_args["path"])["config"] == preview_args["value"]


@pytest.mark.asyncio
async def test_guarded_mcp_session(live_caddy, monkeypatch):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    from caddy_mcp.server import build_server

    monkeypatch.setenv("CADDY_ADMIN_URL", live_caddy.admin_url)
    monkeypatch.setenv("CADDY_READ_ONLY", "0")
    monkeypatch.setenv("CADDY_REQUIRE_ETAG", "1")
    current = live_caddy.get_config()
    config = {**current["config"], "logging": {"logs": {"default": {"level": "ERROR"}}}}
    live_caddy.load_config(config, dry_run=False, if_match=current["etag"])
    args = {"path": "logging/logs/default/level", "value": "WARN"}
    async with Client(build_server()) as mcp:
        doctor = (await mcp.call_tool("doctor", {})).data
        assert doctor["ok"]
        print("doctor → Caddy reachable")

        preview = (await mcp.call_tool("patch_config", args)).data
        assert preview["before"] == "ERROR" and preview["after"] == "WARN"
        print(f"patch_config preview → log level {preview['before']} to {preview['after']}")

        apply = {**args, "dry_run": False, "if_match": preview["etag"]}
        result = (await mcp.call_tool("patch_config", apply)).data
        assert result["ok"]
        print("patch_config apply → log level updated")

        with pytest.raises(ToolError, match="412.*Config changed since read"):
            await mcp.call_tool("patch_config", apply)
        print("patch_config replay → 412 stale ETag")


def test_explain_request_matches_adapted_caddyfile():
    from caddy_mcp.trace import trace_request

    result = adapt_caddyfile("""
{
    admin off
    auto_https off
}
http://example.com {
    handle /api/* {
        reverse_proxy api:80
    }
    handle_path /static/* {
        reverse_proxy static:80
    }
    redir /old /new
    handle {
        reverse_proxy web:80
    }
}
http://routed.example {
    route /r/* {
        reverse_proxy routed:80
    }
    route {
        reverse_proxy fallback:80
    }
}
""")
    config = result["config"]

    def upstream(path, host="example.com"):
        server = trace_request(config, host, path)["servers"][0]
        return server["upstreams"] and server["upstreams"][0]["dial"], server["handlers"][-1]["handler"]

    assert upstream("/api/x") == ("api:80", "reverse_proxy")
    assert upstream("/static/a.css")[0] == "static:80"
    assert upstream("/r/x", "routed.example")[0] == "routed:80"  # route stops at first responder
    assert upstream("/other")[0] == "web:80"
    assert upstream("/old") == (None, "static_response")


def _tagged(routes, chain=()):
    """Fill every route with an X-Trace header handler, an optional subroute and a static_response naming the route."""
    for i, route in enumerate(routes):
        rid = "-".join(map(str, (*chain, i)))
        sub = route.pop("sub", None)
        respond = route.pop("respond", True)
        handle = [{"handler": "headers", "response": {"add": {"X-Trace": [rid]}}}]
        if sub:
            handle.append({"handler": "subroute", "routes": _tagged(sub, (*chain, i))})
        if respond:
            handle.append({"handler": "static_response", "body": rid})
        route["handle"] = handle
    return routes


TRACE_TREES = {
    "terminal-in-subroute": [
        {"sub": [{"terminal": True, "respond": False}], "respond": True},
        {},
    ],
    "group-first-wins": [
        {"match": [{"path": ["/g/*"]}], "group": "g", "respond": False},
        {"match": [{"path": ["/g/*"]}], "group": "g"},
        {"match": [{"path": ["/g/*"]}]},
    ],
    "not-and-path-globs": [
        {"match": [{"path": ["/a?c", "/pre*"], "not": [{"path": ["/pre/skip*"]}]}], "respond": False},
        {"match": [{"path": ["*.css"]}]},
        {"match": [{"path": ["*mid*"]}, {"method": ["POST"]}]},
        {"match": [{"host": ["*.example.test"]}]},
    ],
    "nested-subroutes": [
        {"match": [{"path": ["/n/*"]}], "respond": False, "sub": [
            {"match": [{"method": ["POST"]}], "sub": [{"respond": False}, {}]},
            {"respond": False, "sub": [{"match": [{"path": ["/n/x"]}], "terminal": True, "respond": False}]},
        ]},
        {},
    ],
}
TRACE_REQUESTS = [
    ("a.test", "/", "GET"), ("a.test", "/g/x", "GET"), ("a.test", "/abc", "GET"), ("a.test", "/pre/skip1", "GET"),
    ("a.test", "/pre/z", "GET"), ("a.test", "/s/app.css", "GET"), ("a.test", "/x/MID/y", "POST"),
    ("sub.example.test", "/q", "GET"), ("a.test", "/n/x", "GET"), ("a.test", "/n/y", "POST"), ("a.test", "/n/y", "GET"),
]


@pytest.mark.parametrize("tree", TRACE_TREES)
def test_explain_request_matches_live_requests(live_caddy, tree):
    import httpx

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    routes = _tagged(deepcopy(TRACE_TREES[tree]))
    config = live_caddy.get_config()["config"]
    config["apps"] = {"http": {"servers": {"s": {
        "listen": [f"127.0.0.1:{port}"], "routes": routes, "automatic_https": {"disable": True},
    }}}}
    live_caddy.load_config(config, dry_run=False)
    with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=5) as http:
        for host, path, method in TRACE_REQUESTS:
            live = http.request(method, path, headers={"Host": host})
            trace = live_caddy.explain(host, path, method)["servers"][0]
            assert trace["complete"], (tree, host, path, trace)
            ids = lambda handlers, name: sorted("-".join(map(str, h["route"])) for h in handlers if h["handler"] == name)  # noqa: E731
            assert sorted(live.headers.get_list("x-trace")) == ids(trace["handlers"], "headers"), (tree, host, path, method)
            responders = ids(trace["handlers"], "static_response")
            assert live.text == (responders[0] if responders else ""), (tree, host, path, method)
