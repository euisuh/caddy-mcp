import httpx
import pytest
import respx

from caddy_mcp.client import CaddyAdminClient, CaddyAPIError


@respx.mock
def test_get_config_fetches_root_config():
    respx.get("http://caddy.test/config/").mock(return_value=httpx.Response(200, json={"apps": {}}))
    client = CaddyAdminClient("http://caddy.test")
    assert client.get_config() == {"config": {"apps": {}}, "etag": None}


@respx.mock
def test_get_config_fetches_subpath():
    respx.get("http://caddy.test/config/apps/http").mock(return_value=httpx.Response(200, json={"servers": {}}))
    client = CaddyAdminClient("http://caddy.test")
    assert client.get_config("/apps/http") == {"config": {"servers": {}}, "etag": None}


@respx.mock
def test_load_config_dry_run_does_not_mutate_api():
    respx.get("http://caddy.test/config/").mock(return_value=httpx.Response(200, json={"logging": {}}, headers={"ETag": '"/config/ example"'}))
    client = CaddyAdminClient("http://caddy.test")
    result = client.load_config({"apps": {}}, dry_run=True)
    assert result["dry_run"] is True
    assert result["method"] == "POST"
    assert result["path"] == "/load"
    assert [call.request.method for call in respx.calls] == ["GET"]
    assert result["changes"] == {"added": ["apps"], "removed": ["logging"], "changed": []}
    assert result["etag"] == '"/config/ example"'


@respx.mock
def test_load_config_posts_json_when_not_dry_run():
    route = respx.post("http://caddy.test/load").mock(return_value=httpx.Response(200, json={"ok": True}))
    client = CaddyAdminClient("http://caddy.test")
    assert client.load_config({"apps": {}}, dry_run=False) == {"ok": True}
    assert route.called


@respx.mock
def test_errors_are_actionable_and_redacted():
    respx.get("http://caddy.test/config/").mock(return_value=httpx.Response(500, text="secret-token leaked"))
    client = CaddyAdminClient("http://caddy.test")
    with pytest.raises(CaddyAPIError) as exc:
        client.get_config()
    assert "GET /config/ failed with 500" in str(exc.value)
    assert "secret-token" not in str(exc.value)


@respx.mock
def test_unreachable_admin_api_is_reported():
    respx.get("http://caddy.test/config/").mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(CaddyAPIError, match="was unreachable"):
        CaddyAdminClient("http://caddy.test").get_config()


@respx.mock
def test_non_json_body_is_wrapped():
    respx.post("http://caddy.test/stop").mock(return_value=httpx.Response(200, text="bye"))
    assert CaddyAdminClient("http://caddy.test").stop(dry_run=False) == {"ok": True, "body": "bye"}


@respx.mock
def test_upstream_health_returns_list_and_tolerates_other_shapes():
    respx.get("http://caddy.test/reverse_proxy/upstreams").mock(return_value=httpx.Response(200, content=b"null", headers={"Content-Type": "application/json"}))
    assert CaddyAdminClient("http://caddy.test").upstream_health() == []


@respx.mock
def test_caddy_error_text_is_bounded():
    message = "unknown module: http.handlers.nope " + "x" * 500 + "tail"
    respx.post("http://caddy.test/load").mock(return_value=httpx.Response(400, json={"error": message}))
    with pytest.raises(CaddyAPIError, match="unknown module: http.handlers.nope") as exc:
        CaddyAdminClient("http://caddy.test").load_config({}, dry_run=False)
    assert str(exc.value).endswith(message[:500])


@pytest.mark.parametrize("status,body", [(307, ""), (200, "<html>unexpected</html>")])
@respx.mock
def test_mutation_rejects_redirects_and_non_json_responses(status, body):
    respx.post("http://caddy.test/load").mock(
        return_value=httpx.Response(status, text=body, headers={"Location": "http://other.test/load"})
    )
    with pytest.raises(CaddyAPIError) as exc:
        CaddyAdminClient("http://caddy.test").load_config({}, dry_run=False)
    assert exc.value.status_code == status
    assert len(respx.calls) == 1


@respx.mock
def test_patch_serializes_null_and_sends_etag():
    route = respx.patch("http://caddy.test/config/logging").mock(return_value=httpx.Response(200))
    client = CaddyAdminClient("http://caddy.test")
    client.patch_config("logging", None, dry_run=False, if_match='"/config/ revision"')
    request = route.calls.last.request
    assert request.content == b"null"
    assert request.headers["If-Match"] == '"/config/ revision"'


@pytest.mark.parametrize("response", [httpx.Response(404), httpx.Response(200, content=b"null")])
@respx.mock
def test_patch_preview_identifies_missing_path(response):
    respx.get("http://caddy.test/config/logging").mock(return_value=response)
    if response.is_success:
        respx.get("http://caddy.test/config/").mock(return_value=httpx.Response(200, json={}))
    with pytest.raises(CaddyAPIError, match="Path does not exist; use POST/PUT"):
        CaddyAdminClient("http://caddy.test").patch_config("logging", {})


@respx.mock
def test_preview_array_insert_and_delete():
    url = "http://caddy.test/config/routes"
    tag = '"/config/routes revision"'
    respx.get(url).mock(return_value=httpx.Response(200, json=["old"], headers={"ETag": tag}))
    client = CaddyAdminClient("http://caddy.test")
    inserted = client.patch_config("routes/1", "new", method="PUT")
    deleted = client.patch_config("routes/0", None, method="DELETE")
    appended = client.patch_config("routes/...", ["new", "next"], method="POST")
    assert appended["after"] == ["old", "new", "next"] and appended["etag"] == tag
    assert inserted["before"] == deleted["before"] == ["old"]
    assert inserted["after"] == ["old", "new"] and deleted["after"] == []
    assert inserted["etag"] == deleted["etag"] == tag


def test_ignores_environment_proxies(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.test")
    with pytest.MonkeyPatch.context() as patch:
        original = httpx.Client
        seen = {}

        def create(**kwargs):
            seen.update(kwargs)
            return original(**kwargs)

        patch.setattr(httpx, "Client", create)
        CaddyAdminClient("http://caddy.test").close()
    assert seen["trust_env"] is False


def test_inventory_includes_nested_response_route_hosts():
    from caddy_mcp.client import _walk_handlers

    proxy = {"handler": "reverse_proxy", "routes": None}
    response = {"routes": [{"match": [{"host": ["inner.test"]}], "handle": [proxy]}]}
    route = {"match": [{"host": ["outer.test"]}], "handle": [
        {"handler": "reverse_proxy", "handle_response": [response]},
    ]}
    assert _walk_handlers(route)[-1] == (proxy, ["outer.test", "inner.test"])
