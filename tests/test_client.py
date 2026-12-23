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
    assert client.load_config({"apps": {}}, dry_run=False, allow_admin_change=True) == {"ok": True}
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
        CaddyAdminClient("http://caddy.test").load_config({}, dry_run=False, allow_admin_change=True)
    assert str(exc.value).endswith(message[:500])


@pytest.mark.parametrize("status,body", [(307, ""), (200, "<html>unexpected</html>")])
@respx.mock
def test_mutation_rejects_redirects_and_non_json_responses(status, body):
    respx.post("http://caddy.test/load").mock(
        return_value=httpx.Response(status, text=body, headers={"Location": "http://other.test/load"})
    )
    with pytest.raises(CaddyAPIError) as exc:
        CaddyAdminClient("http://caddy.test").load_config({}, dry_run=False, allow_admin_change=True)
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


@respx.mock
def test_indexed_patch_preview_uses_one_outer_array_snapshot():
    url = "http://caddy.test/config/routes"
    tag = '"/config/routes revision"'
    node = {"handle": [{"upstreams": [{"dial": "app:3000"}]}]}
    respx.get(url).respond(json=[node], headers={"ETag": tag})
    apply = respx.patch(f"{url}/%30/handle/0/upstreams/0/dial").respond(200)
    client = CaddyAdminClient("http://caddy.test")
    path = "routes/%30/handle/0/upstreams/0/dial"
    preview = client.patch_config(path, "app:4000")
    assert [call.request.method for call in respx.calls] == ["GET"]
    assert (preview["before"], preview["after"], preview["etag"]) == ("app:3000", "app:4000", tag)
    with pytest.raises(ValueError, match="outermost array ETag"):
        client.patch_config(path, "app:4000", dry_run=False, if_match='"/config/routes/0/handle inner"')
    assert not apply.called
    client.patch_config(path, "app:4000", dry_run=False, if_match=tag)
    assert apply.calls.last.request.headers["If-Match"] == tag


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
    response = {"match": {"status_code": [2]}, "routes": [
        {"match": [{"host": ["inner.test", "outer.test"]}], "handle": [proxy]},
    ]}
    route = {"match": [{"host": ["outer.test"]}], "handle": [
        {"handler": "reverse_proxy", "handle_response": [response]},
    ]}
    assert list(_walk_handlers(route))[-1] == (proxy, ["outer.test", "inner.test"])


@respx.mock
def test_inventory_bounds_inherited_host_output(monkeypatch):
    monkeypatch.setattr("caddy_mcp.client.MAX_PREVIEW_BYTES", 512)
    proxy = {"handler": "reverse_proxy", "upstreams": [{"dial": "localhost:9000"}]}
    route = {"match": [{"host": ["é" * 60] * 20}], "handle": [proxy]}
    config = {"apps": {"http": {"servers": {"demo": {"routes": [route]}}}}}
    root = respx.get("http://caddy.test/config/").respond(json=config)
    client = CaddyAdminClient("http://caddy.test")
    assert client.reverse_proxy_upstreams()[0]["hosts"] == ["é" * 60]
    route["handle"] *= 4
    root.respond(json=config)
    with pytest.raises(CaddyAPIError, match="inventory exceeded"):
        client.reverse_proxy_upstreams()


@respx.mock
def test_dict_preview_conflict_and_missing_delete():
    respx.get("http://caddy.test/config/logging").respond(json={"existing": None})
    respx.get("http://caddy.test/config/logging/existing").respond(content=b"null")
    respx.get("http://caddy.test/config/logging/missing").respond(content=b"null")
    client = CaddyAdminClient("http://caddy.test")
    with pytest.raises(CaddyAPIError, match="409"):
        client.patch_config("logging/existing", {}, method="PUT")
    with pytest.raises(CaddyAPIError, match="404"):
        client.patch_config("logging/missing", None, method="DELETE")


@pytest.mark.parametrize("path", ["admin/listen", "config/ADMIN", "%61dmin/origins", ""])
@respx.mock
def test_patch_admin_guard(path):
    with pytest.raises(ValueError, match="allow_admin_change"):
        CaddyAdminClient("http://caddy.test").patch_config(path, None, dry_run=False, method="DELETE")
    assert not respx.calls


@respx.mock
def test_admin_change_requires_explicit_override():
    base = "http://caddy.test"
    tag = '"/config/ revision"'
    respx.get(f"{base}/config/").respond(json={"admin": {"listen": ":20999"}}, headers={"ETag": tag})
    load = respx.post(f"{base}/config/").respond(200)
    patch = respx.patch(f"{base}/config/admin/listen").respond(200)
    client = CaddyAdminClient(base)
    config = {"admin": {"listen": ":2019"}}
    assert client.load_config(config)["warnings"]
    with pytest.raises(ValueError, match="allow_admin_change"):
        client.load_config(config, dry_run=False, if_match=tag)
    assert not load.called
    client.load_config(config, dry_run=False, if_match=tag, allow_admin_change=True)
    client.patch_config("admin/listen", ":2019", dry_run=False, if_match=tag, allow_admin_change=True)
    assert load.called and patch.called


@respx.mock
def test_response_size_limit(monkeypatch):
    import gzip

    monkeypatch.setattr("caddy_mcp.client.MAX_RESPONSE_BYTES", 128)
    url = "http://caddy.test/config/"
    route = respx.get(url).respond(content=b"x" * 129)
    client = CaddyAdminClient("http://caddy.test")
    with pytest.raises(CaddyAPIError, match="size limit"):
        client.get_config()
    assert route.calls.last.request.headers["Accept-Encoding"] == "identity"

    route.respond(content=gzip.compress(b"x" * 4096), headers={"Content-Encoding": "gzip"})
    with pytest.raises(CaddyAPIError, match="compressed response"):
        client.get_config()


@respx.mock
def test_diff_config_reports_nested_paths_and_cap():
    before = {"apps": {"routes": [{"foo/bar": 1, "til~de": False}]}}
    tag = '"/config/ revision"'
    respx.get("http://caddy.test/config/").respond(json=before, headers={"ETag": tag})
    client = CaddyAdminClient("http://caddy.test")
    result = client.diff_config({"apps": {"routes": [{"foo/bar": 2, "new": True}]}})
    assert result == {
        "etag": tag, "truncated": False,
        "patch": [
            {"op": "replace", "path": "/apps/routes/0/foo~1bar", "value": 2},
            {"op": "add", "path": "/apps/routes/0/new", "value": True},
            {"op": "remove", "path": "/apps/routes/0/til~0de"},
        ],
    }
    limited = client.diff_config({str(index): index for index in range(201)})
    assert len(limited["patch"]) == 200 and limited["truncated"]


@respx.mock
def test_diff_config_bounds_repeated_pointer_prefixes(monkeypatch):
    from caddy_mcp import client as client_module

    prefix = "é~/" * 30_000
    before = {prefix: [False] * 200}
    after = {prefix: [True] * 200}
    respx.get("http://caddy.test/config/").respond(json=before)
    original = client_module._diff
    generated = 0

    def track(before, after, path=""):
        nonlocal generated
        for operation in original(before, after, path):
            if not path:
                generated += 1
            yield operation

    monkeypatch.setattr(client_module, "_diff", track)
    client = CaddyAdminClient("http://caddy.test")
    try:
        with pytest.raises(ValueError, match="size limit"):
            client.diff_config(after)
        assert 0 < generated < 30
    finally:
        client.close()


def test_rejects_unrelated_etag_scope():
    with pytest.raises(ValueError, match="cover the target"):
        CaddyAdminClient("http://caddy.test").patch_config(
            "logging", {}, dry_run=False, if_match='"/config/apps revision"',
        )


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
def test_structural_array_edits_reject_element_etag(method):
    client = CaddyAdminClient("http://caddy.test")
    with pytest.raises(ValueError, match="parent or an ancestor ETag"):
        client.patch_config("routes/%30", None, method=method, dry_run=False, if_match='"/config/routes/0 revision"')
    client.close()


@respx.mock
def test_large_and_deep_candidates_are_rejected_before_admin_requests():
    client = CaddyAdminClient("http://caddy.test")
    deep = {}
    for _ in range(70):
        deep = {"child": deep}
    with pytest.raises(ValueError, match="nesting limit"):
        client.diff_config(deep)
    value = "é" * (1024 * 1024)
    for call in (lambda: client.patch_config("routes", value), lambda: client.load_config({"x": value})):
        with pytest.raises(ValueError, match="size limit"):
            call()
    assert not respx.calls


@respx.mock
def test_preview_bounds_serialized_patch_result():
    respx.get("http://caddy.test/config/routes").respond(json=["a" * (2 * 1024 * 1024)])
    client = CaddyAdminClient("http://caddy.test")
    with pytest.raises(ValueError, match="size limit"):
        client.patch_config("routes/0", "another", method="POST")


@respx.mock
def test_load_preview_distinguishes_boolean_from_number(monkeypatch):
    monkeypatch.delenv("CADDY_ENABLE_LOCAL_VALIDATION", raising=False)
    respx.get("http://caddy.test/config/").respond(json={"items": [True]})
    client = CaddyAdminClient("http://caddy.test")
    assert client.load_config({"items": [1]})["changes"]["changed"] == ["items"]
