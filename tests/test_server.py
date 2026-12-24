import json
from unittest.mock import patch

import httpx
import pytest
import respx
from fastmcp import Client
from fastmcp.exceptions import ToolError

from caddy_mcp.server import build_server

BASE = "http://caddy.test"
ALL_TOOLS = {
    "get_config",
    "diff_config",
    "diff_fleet",
    "explain_request",
    "lint_config",
    "doctor",
    "list_reverse_proxy_upstreams",
    "get_upstream_health",
    "validate_caddyfile_text",
    "adapt_caddyfile_text",
    "load_config",
    "patch_config",
    "stop_caddy",
}
MUTATING = {"load_config", "patch_config", "stop_caddy"}
PROVISIONING = {"validate_caddyfile_text"}

CONFIG = {
    "apps": {
        "http": {
            "servers": {
                "srv0": {
                    "routes": [
                        {
                            "match": [{"host": ["a.example.com"]}],
                            "handle": [
                                {"handler": "subroute", "routes": [
                                    {"handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "app:3000"}]}]}
                                ]}
                            ],
                        },
                        {"handle": [{"handler": "static_response"}]},
                    ]
                }
            }
        }
    }
}


@pytest.fixture(autouse=True)
def admin_url(monkeypatch):
    monkeypatch.setenv("CADDY_ADMIN_URL", BASE)
    monkeypatch.delenv("CADDY_READ_ONLY", raising=False)
    monkeypatch.setenv("CADDY_ENABLE_LOCAL_VALIDATION", "1")
    monkeypatch.setenv("CADDY_ALLOW_STOP", "1")
    monkeypatch.delenv("CADDY_EXPOSE_SECRETS", raising=False)


async def call(name, args=None):
    async with Client(build_server()) as client:
        return (await client.call_tool(name, args or {})).data


@pytest.mark.asyncio
async def test_tool_registry():
    async with Client(build_server()) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert tools.keys() == ALL_TOOLS
        assert all(tools[name].annotations.readOnlyHint for name in ALL_TOOLS - MUTATING - PROVISIONING)
        assert tools["validate_caddyfile_text"].annotations is None
        assert all(tools[name].annotations.destructiveHint for name in MUTATING)
        assert tools["stop_caddy"].annotations.idempotentHint is False


@pytest.mark.asyncio
async def test_read_only_hides_mutating_tools(monkeypatch):
    monkeypatch.setenv("CADDY_READ_ONLY", "1")
    async with Client(build_server()) as client:
        assert {t.name for t in await client.list_tools()} == ALL_TOOLS - MUTATING - PROVISIONING - {"adapt_caddyfile_text"}


@pytest.mark.asyncio
@respx.mock
async def test_get_config_tool():
    route = respx.get(f"{BASE}/config/apps/http").mock(return_value=httpx.Response(200, json={"servers": {}}))
    assert await call("get_config", {"path": "apps/http"}) == {"config": {"servers": {}}, "etag": None}
    assert route.called


@pytest.mark.asyncio
@respx.mock
async def test_get_config_tool_surfaces_redacted_error():
    respx.get(f"{BASE}/config/").mock(return_value=httpx.Response(500, text="secret"))
    with pytest.raises(ToolError) as exc:
        await call("get_config")
    assert "500" in str(exc.value) and "secret" not in str(exc.value)


@pytest.mark.asyncio
@respx.mock
async def test_live_credentials_are_redacted_across_mcp_outputs(monkeypatch):
    pem = "-----BEGIN PRIVATE KEY-----\nfixture-only\n-----END PRIVATE KEY-----"
    token = "fixture-cloudflare-credential"
    config = {
        "apps": {"tls": {
            "certificates": {"load_pem": [{"key": pem}]},
            "automation": {"provider": {"name": "cloudflare", "api_token": token}},
        }},
    }
    token_path = "apps/tls/automation/provider/api_token"
    tag = '"/config/ revision"'
    respx.get(f"{BASE}/config/").respond(json=config, headers={"ETag": tag})
    respx.get(f"{BASE}/config/{token_path}").respond(json=token)
    root = await call("get_config")
    child = await call("get_config", {"path": token_path})
    assert child["config"] == root["config"]["apps"]["tls"]["automation"]["provider"]["api_token"]
    async with Client(build_server()) as client:
        resource = await client.read_resource("caddy://config")
    preview = await call("patch_config", {"path": token_path, "value": "replacement"})
    diff = await call("diff_config", {"config": {"apps": {"tls": {"certificates": {"load_pem": [{"key": "next"}]}}}}})
    for output in (root, resource, preview, diff):
        assert "[REDACTED:" in str(output)
        assert pem not in str(output) and "fixture-only" not in str(output) and token not in str(output)
    assert preview["before"] == child["config"]
    for tool, args in (
        ("load_config", {"config": root["config"]}),
        ("patch_config", {"path": token_path, "value": child["config"]}),
    ):
        with pytest.raises(ToolError, match="redaction marker"):
            await call(tool, {**args, "dry_run": False, "if_match": tag})
    assert all(request.request.method == "GET" for request in respx.calls)
    monkeypatch.setenv("CADDY_EXPOSE_SECRETS", "1")
    assert (await call("get_config"))["config"] == config


@pytest.mark.asyncio
@respx.mock
async def test_list_reverse_proxy_upstreams_tool_walks_subroutes():
    respx.get(f"{BASE}/config/").mock(return_value=httpx.Response(200, json=CONFIG))
    assert await call("list_reverse_proxy_upstreams") == [
        {"server": "srv0", "route_index": 0, "hosts": ["a.example.com"], "upstreams": [{"dial": "app:3000"}]}
    ]


@pytest.mark.asyncio
@respx.mock
async def test_list_reverse_proxy_upstreams_empty_config():
    respx.get(f"{BASE}/config/").mock(return_value=httpx.Response(200, content=b"null", headers={"Content-Type": "application/json"}))
    assert await call("list_reverse_proxy_upstreams") == []


@pytest.mark.asyncio
@respx.mock
async def test_get_upstream_health_tool():
    payload = [{"address": "app:3000", "num_requests": 2, "fails": 1}]
    respx.get(f"{BASE}/reverse_proxy/upstreams").mock(return_value=httpx.Response(200, json=payload))
    assert await call("get_upstream_health") == payload


@pytest.mark.asyncio
async def test_validate_caddyfile_text_tool():
    done = type("C", (), {"returncode": 1, "stdout": "", "stderr": "bad"})()
    with patch("caddy_mcp.caddyfile._run_caddy", return_value=done):
        result = await call("validate_caddyfile_text", {"caddyfile": "nope {"})
    assert result["valid"] is False and result["stderr"] == "bad"


@pytest.mark.asyncio
@respx.mock
async def test_validation_diagnostics_are_redacted():
    respx.get(f"{BASE}/config/").respond(json={})
    done = type("C", (), {
        "returncode": 1, "stdout": "fixture stdout",
        "stderr": 'invalid Bearer fixture {"password": "fixture \\"quoted\\" value"}',
    })()
    with patch("caddy_mcp.caddyfile._run_caddy", return_value=done):
        results = [
            await call("validate_caddyfile_text", {"caddyfile": "nope {"}),
            (await call("load_config", {"config": {}}))["validation"],
        ]
    for result in results:
        assert "stdout" not in result
        assert result["stderr"] == 'invalid [REDACTED] {"password": [REDACTED]}'


@pytest.mark.asyncio
async def test_adapt_caddyfile_text_tool_dry_run_and_real():
    assert (await call("adapt_caddyfile_text", {"caddyfile": "x", "dry_run": True}))["dry_run"] is True
    done = type("C", (), {"returncode": 0, "stdout": json.dumps({"apps": {}}), "stderr": ""})()
    with patch("caddy_mcp.caddyfile._run_caddy", return_value=done):
        result = await call("adapt_caddyfile_text", {"caddyfile": "x"})
    assert result == {"ok": True, "config": {"apps": {}}}


@pytest.mark.asyncio
@respx.mock
async def test_load_config_tool_dry_run_then_apply():
    route = respx.post(f"{BASE}/config/").mock(return_value=httpx.Response(200))
    respx.get(f"{BASE}/config/").mock(return_value=httpx.Response(200, json={}, headers={"ETag": '"/config/ revision"'}))
    with patch("caddy_mcp.client.validate_json_config", return_value={"valid": True}):
        preview = await call("load_config", {"config": {"apps": {}}})
    assert preview["validation"]["valid"] is True
    assert preview["dry_run"] is True and not route.called
    with pytest.raises(ToolError, match="requires if_match"):
        await call("load_config", {"config": {"apps": {}}, "dry_run": False})
    assert not route.called
    assert await call("load_config", {"config": {"apps": {}}, "dry_run": False, "if_match": preview["etag"]}) == {"ok": True}
    assert route.calls.last.request.headers["If-Match"] == preview["etag"]
    assert json.loads(route.calls.last.request.content) == {"apps": {}}


@pytest.mark.asyncio
@respx.mock
async def test_patch_config_tool_dry_run_then_apply():
    route = respx.patch(f"{BASE}/config/apps/http/servers/srv0/listen").mock(return_value=httpx.Response(200))
    args = {"path": "/config/apps/http/servers/srv0/listen", "value": [":8443"]}
    tag = '"/config/ revision"'
    respx.get(f"{BASE}/config/").respond(
        json={"apps": {"http": {"servers": {"srv0": {"listen": [":443"]}}}}},
        headers={"ETag": tag},
    )
    preview = await call("patch_config", args)
    assert preview["before"] == [":443"] and preview["after"] == [":8443"]
    assert preview["dry_run"] is True and preview["path"] == "/config/apps/http/servers/srv0/listen"
    assert not route.called
    with pytest.raises(ToolError, match="requires if_match"):
        await call("patch_config", {**args, "dry_run": False})
    assert not route.called
    await call("patch_config", {**args, "dry_run": False, "if_match": preview["etag"]})
    assert route.calls.last.request.headers["If-Match"] == tag
    assert json.loads(route.calls.last.request.content) == [":8443"]


@pytest.mark.asyncio
@respx.mock
async def test_stop_caddy_tool_dry_run_then_apply():
    route = respx.post(f"{BASE}/stop").mock(return_value=httpx.Response(200))
    assert (await call("stop_caddy"))["dry_run"] is True and not route.called
    await call("stop_caddy", {"dry_run": False})
    assert route.called


@pytest.mark.asyncio
async def test_stop_tool_is_disabled_by_default(monkeypatch):
    monkeypatch.delenv("CADDY_ALLOW_STOP")
    async with Client(build_server()) as client:
        assert "stop_caddy" not in {tool.name for tool in await client.list_tools()}


@pytest.mark.asyncio
async def test_local_execution_tools_are_opt_in(monkeypatch):
    monkeypatch.delenv("CADDY_ENABLE_LOCAL_VALIDATION")
    async with Client(build_server()) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert names == ALL_TOOLS - {"adapt_caddyfile_text", "validate_caddyfile_text"}


@pytest.mark.asyncio
@respx.mock
async def test_doctor_and_resources():
    respx.get(f"{BASE}/config/").mock(return_value=httpx.Response(200, json=CONFIG))
    payload = [{"address": "app:3000", "num_requests": 0, "fails": 1}]
    respx.get(f"{BASE}/reverse_proxy/upstreams").mock(return_value=httpx.Response(200, json=payload))
    async with Client(build_server()) as client:
        result = (await client.call_tool("doctor", {})).data
        assert result["ok"] is False
        assert result["failing_upstreams"] == payload
        assert result["routes"][0]["hosts"] == ["a.example.com"]
        config = await client.read_resource("caddy://config")
        upstreams = await client.read_resource("caddy://upstreams")
        assert json.loads(config[0].text)["config"] == CONFIG
        assert json.loads(upstreams[0].text) == payload


@pytest.mark.parametrize("transport", ["stdio", "sse", "http"])
def test_main_selects_transport(monkeypatch, transport):
    from caddy_mcp.server import main

    monkeypatch.setenv("MCP_TRANSPORT", transport)
    monkeypatch.setenv("MCP_HOST", "127.0.0.1")
    monkeypatch.setenv("MCP_PORT", "8001")
    with patch("caddy_mcp.server.build_server") as build:
        main()
    kwargs = build.return_value.run.call_args.kwargs
    if transport == "stdio":
        assert kwargs == {}
    else:
        assert (kwargs["transport"], kwargs["host"], kwargs["port"]) == (transport, "127.0.0.1", 8001)
        assert kwargs["middleware"]


def test_main_rejects_invalid_ports_and_open_binds(monkeypatch):
    from caddy_mcp.server import main

    monkeypatch.setenv("MCP_TRANSPORT", "http")
    monkeypatch.setenv("MCP_PORT", "invalid")
    with pytest.raises(SystemExit, match="MCP_PORT"):
        main()
    monkeypatch.setenv("MCP_PORT", "8000")
    monkeypatch.setenv("MCP_HOST", "0.0.0.0")
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="MCP_BEARER_TOKEN"):
        main()


@pytest.mark.asyncio
async def test_streamable_http_checks_bearer_token(monkeypatch):
    from caddy_mcp.server import get_sse_middleware

    monkeypatch.setenv("MCP_BEARER_TOKEN", "test-token")
    app = build_server().http_app(transport="http", middleware=get_sse_middleware())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000") as client:
        assert (await client.get("/healthz")).status_code == 200
        assert (await client.post("/mcp", json={})).status_code == 401


@pytest.mark.asyncio
async def test_http_rejects_untrusted_host_or_origin(monkeypatch):
    from caddy_mcp.server import get_sse_middleware

    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.delenv("MCP_ALLOWED_HOSTS", raising=False)
    app = build_server().http_app(transport="http", middleware=get_sse_middleware())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000") as client:
        for headers in (
            {"Host": "evil.example", "Origin": "http://evil.example"},
            {"Origin": "http://evil.example"},
            {"Host": "evil.example"},
            {"Origin": "http://localhost:8000/mcp"},
        ):
            assert (await client.post("/mcp", headers=headers, json={})).status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(("transport", "path"), [("http", "/mcp"), ("sse", "/messages/")])
async def test_http_rejects_oversized_declared_and_chunked_bodies(monkeypatch, transport, path):
    from caddy_mcp.server import get_sse_middleware

    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.setattr("caddy_mcp.http.MAX_REQUEST_BYTES", 8)
    app = build_server().http_app(transport=transport, middleware=get_sse_middleware())

    async def chunks():
        yield b"1234"
        yield b"56789"
        pytest.fail("Middleware read past the limit")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:8000") as client:
        assert (await client.post(path, headers={"Content-Length": "9"}, content=chunks())).status_code == 413
        assert (await client.post(path, content=chunks())).status_code == 413


@pytest.mark.asyncio
async def test_request_limit_replays_body_at_limit(monkeypatch):
    from starlette.requests import Request
    from starlette.responses import Response

    from caddy_mcp.http import RequestBodyLimitMiddleware

    monkeypatch.setattr("caddy_mcp.http.MAX_REQUEST_BYTES", 8)

    async def echo(scope, receive, send):
        body = await Request(scope, receive).body()
        await Response(body)(scope, receive, send)

    async def chunks():
        yield b"1234"
        yield b"5678"

    app = RequestBodyLimitMiddleware(echo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post("/", content=chunks())
    assert result.status_code == 200 and result.content == b"12345678"


@pytest.mark.asyncio
@respx.mock
async def test_lint_config_and_previews_share_policy_findings():
    server = {
        "trusted_proxies": {"source": "static", "ranges": ["::/0"]},
        "routes": [{"handle": [{"handler": "file_server", "browse": {}}]}],
    }
    path = "apps/http/servers/demo"
    config = {"apps": {"http": {"servers": {"demo": server}}}}
    findings = await call("lint_config", {"config": config})
    assert [finding["rule_id"] for finding in findings] == ["CADDY003", "CADDY004", "CADDY009"]
    assert not respx.calls
    respx.get(f"{BASE}/config/").respond(json={"apps": {"http": {"servers": {"demo": {}}}}})
    with patch("caddy_mcp.client.validate_json_config", return_value={"valid": True}):
        assert (await call("load_config", {"config": config}))["policy_findings"] == findings
    assert (await call("patch_config", {"path": path, "value": server}))["policy_findings"] == findings


def test_read_only_accepts_on_and_rejects_typos(monkeypatch):
    monkeypatch.setenv("CADDY_READ_ONLY", "invalid")
    with pytest.raises(ValueError, match="CADDY_READ_ONLY"):
        build_server()


@pytest.mark.asyncio
async def test_read_only_on_hides_mutations(monkeypatch):
    monkeypatch.setenv("CADDY_READ_ONLY", "on")
    async with Client(build_server()) as client:
        assert {t.name for t in await client.list_tools()} == ALL_TOOLS - MUTATING - PROVISIONING - {"adapt_caddyfile_text"}


@pytest.mark.asyncio
@respx.mock
async def test_fleet_drift_proposes_offline_remediation_in_read_only_mode(monkeypatch):
    monkeypatch.setenv("CADDY_READ_ONLY", "1")
    desired = {"logging": {"level": "INFO"}}
    result = await call("diff_fleet", {
        "desired": desired,
        "snapshots": {"west": {"logging": {"level": "DEBUG"}}, "east": desired},
    })
    assert result == {
        "drifted": ["west"],
        "instances": {
            "east": {"patch": [], "truncated": False},
            "west": {"patch": [{"op": "replace", "path": "/logging/level", "value": "INFO"}], "truncated": False},
        },
    }
    assert not respx.calls
    with pytest.raises(ToolError, match="1 to 16"):
        await call("diff_fleet", {"desired": desired, "snapshots": {}})


@pytest.mark.asyncio
@respx.mock
async def test_etag_requirement_can_be_disabled(monkeypatch):
    monkeypatch.setenv("CADDY_REQUIRE_ETAG", "off")
    tag = '"/config/ checked"'
    respx.get(f"{BASE}/config/").respond(json={"logging": {}}, headers={"ETag": tag})
    route = respx.patch(f"{BASE}/config/logging").respond(200)
    await call("patch_config", {"path": "logging", "value": {}, "dry_run": False})
    assert route.calls.last.request.headers["If-Match"] == tag


@pytest.mark.asyncio
@respx.mock
async def test_diff_caddyfile_requires_opt_in_and_adapts(monkeypatch):
    monkeypatch.delenv("CADDY_ENABLE_LOCAL_VALIDATION")
    args = {"caddyfile_text": "trusted text"}
    with pytest.raises(ToolError, match="CADDY_ENABLE_LOCAL_VALIDATION"):
        await call("diff_config", args)
    monkeypatch.setenv("CADDY_ENABLE_LOCAL_VALIDATION", "1")
    respx.get(f"{BASE}/config/").respond(json={})
    with patch("caddy_mcp.server.adapt_caddyfile", return_value={"ok": True, "config": {"apps": {}}}):
        result = await call("diff_config", args)
    assert result["patch"] == [{"op": "add", "path": "/apps", "value": {}}]


@pytest.mark.asyncio
async def test_read_only_disables_caddyfile_diff_even_with_local_validation():
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setenv("CADDY_READ_ONLY", "1")
        with patch("caddy_mcp.server.adapt_caddyfile") as adapt:
            with pytest.raises(ToolError, match="requires write mode"):
                await call("diff_config", {"caddyfile_text": ":8080"})
            adapt.assert_not_called()


@pytest.mark.asyncio
async def test_slow_upload_times_out_and_releases_its_buffer(monkeypatch):
    import asyncio

    from starlette.requests import Request
    from starlette.responses import Response

    from caddy_mcp.http import RequestBodyLimitMiddleware

    monkeypatch.setattr("caddy_mcp.http.MAX_BUFFERED_REQUESTS", 1)
    monkeypatch.setattr("caddy_mcp.http.BODY_READ_TIMEOUT", 0.1)
    started = asyncio.Event()

    async def echo(scope, receive, send):
        await Response(await Request(scope, receive).body())(scope, receive, send)

    async def slow_body():
        yield b"first chunk"
        started.set()
        await asyncio.Event().wait()

    app = RequestBodyLimitMiddleware(echo)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        slow = asyncio.create_task(client.post("/", content=slow_body()))
        try:
            await asyncio.wait_for(started.wait(), timeout=1)
            assert (await client.post("/", content=b"second")).status_code == 503
            assert (await asyncio.wait_for(slow, timeout=1)).status_code == 408
            recovered = await client.post("/", content=b"third")
            assert recovered.status_code == 200 and recovered.content == b"third"
        finally:
            if not slow.done():
                slow.cancel()
                await asyncio.gather(slow, return_exceptions=True)


@pytest.mark.parametrize("value", ["0", "-1", "abc", "nan", "inf"])
def test_admin_timeout_rejects_bad_values(monkeypatch, value):
    monkeypatch.setenv("CADDY_ADMIN_TIMEOUT", value)
    with pytest.raises(SystemExit, match="CADDY_ADMIN_TIMEOUT"):
        build_server()


def test_admin_timeout_is_passed_to_client(monkeypatch):
    monkeypatch.setenv("CADDY_ADMIN_TIMEOUT", "42.5")
    seen = {}
    real = __import__("caddy_mcp.server", fromlist=["x"]).CaddyAdminClient
    monkeypatch.setattr("caddy_mcp.server.CaddyAdminClient", lambda *a, **k: seen.update(k) or real(*a, **k))
    build_server()
    assert seen["timeout"] == 42.5
