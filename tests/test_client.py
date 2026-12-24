import httpx
import pytest
import respx

from caddy_mcp.client import CaddyAdminClient, CaddyAPIError, diff_fleet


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
def test_header_subpath_and_fleet_snapshot_use_the_same_marker():
    url = "http://caddy.test/config/"
    desired = {"headers": {"aUtHoRiZaTiOn": ["Bearer fixture"]}}
    respx.get(url).respond(json=desired)
    respx.get(url + "headers/aUtHoRiZaTiOn").respond(json=["Bearer fixture"])
    client = CaddyAdminClient("http://caddy.test")
    snapshot = client.get_config()["config"]
    marker = snapshot["headers"]["aUtHoRiZaTiOn"]
    assert marker.startswith("[REDACTED:")
    assert client.get_config("headers/aUtHoRiZaTiOn")["config"] == marker
    assert diff_fleet(desired, {"instance": snapshot})["drifted"] == []
    with pytest.raises(ValueError, match="redaction marker"):
        client.load_config(snapshot)
    with pytest.raises(ValueError, match="redaction marker"):
        client.patch_config("headers/aUtHoRiZaTiOn", marker)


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
    respx.get("http://caddy.test/config/").respond(json={"logging": {}}, headers={"ETag": '"/config/ revision"'})
    route = respx.patch("http://caddy.test/config/logging").mock(return_value=httpx.Response(200))
    client = CaddyAdminClient("http://caddy.test")
    client.patch_config("logging", None, dry_run=False, if_match='"/config/ revision"')
    request = route.calls.last.request
    assert request.content == b"null"
    assert request.headers["If-Match"] == '"/config/ revision"'


@respx.mock
def test_patch_checks_scoped_etag_then_guards_the_validated_root():
    base = "http://caddy.test/config/"
    root_tag = '"/config/ revision"'
    leaf_tag = '"/config/logging leaf"'
    respx.get(base).respond(json={"logging": {}}, headers={"ETag": root_tag})
    respx.get(f"{base}logging").respond(json={}, headers={"ETag": leaf_tag})
    write = respx.patch(f"{base}logging").respond(200)
    client = CaddyAdminClient("http://caddy.test")
    with pytest.raises(CaddyAPIError, match="412"):
        client.patch_config("logging", {}, dry_run=False, if_match='"/config/logging stale"')
    assert not write.called
    client.patch_config("logging", {}, dry_run=False, if_match=leaf_tag)
    assert write.calls.last.request.headers["If-Match"] == root_tag


@pytest.mark.parametrize("config", [{}, {"parent": {}}])
@respx.mock
def test_patch_preview_identifies_missing_path(config):
    respx.get("http://caddy.test/config/").respond(json=config)
    with pytest.raises(CaddyAPIError, match="Path does not exist"):
        CaddyAdminClient("http://caddy.test").patch_config("parent/logging", {})


@respx.mock
def test_preview_array_insert_and_delete():
    tag = '"/config/ revision"'
    respx.get("http://caddy.test/config/").respond(json={"routes": ["old"]}, headers={"ETag": tag})
    client = CaddyAdminClient("http://caddy.test")
    inserted = client.patch_config("routes/1", "new", method="PUT")
    deleted = client.patch_config("routes/0", None, method="DELETE")
    appended = client.patch_config("routes/...", ["new", "next"], method="POST")
    assert appended["after"] == ["old", "new", "next"] and appended["etag"] == tag
    assert inserted["before"] == deleted["before"] == ["old"]
    assert inserted["after"] == ["old", "new"] and deleted["after"] == []
    assert inserted["etag"] == deleted["etag"] == tag


@respx.mock
def test_indexed_patch_preview_uses_one_root_snapshot():
    url = "http://caddy.test/config/routes"
    tag = '"/config/ revision"'
    node = {"handle": [{"upstreams": [{"dial": "app:3000"}]}]}
    respx.get("http://caddy.test/config/").respond(json={"routes": [node]}, headers={"ETag": tag})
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


def test_unix_admin_socket_uses_http_transport(monkeypatch):
    def transport(*, uds):
        assert uds == "/run/caddy/admin.sock"

        def respond(request):
            assert str(request.url) == "http://localhost/config/"
            return httpx.Response(200, json={"apps": {}})

        return httpx.MockTransport(respond)

    monkeypatch.setattr(httpx, "HTTPTransport", transport)
    client = CaddyAdminClient("unix//run/caddy/admin.sock")
    try:
        assert client.get_config()["config"] == {"apps": {}}
    finally:
        client.close()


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
    respx.get("http://caddy.test/config/").respond(json={"logging": {"existing": None}})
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

    def track(before, after, path=()):
        nonlocal generated
        for operation in original(before, after, path):
            if not path:
                generated += 1
            yield operation

    monkeypatch.setattr(client_module, "_diff", track)
    client = CaddyAdminClient("http://caddy.test")
    try:
        result = client.diff_config(after)
        assert result["truncated"]
        assert 0 < len(result["patch"]) < generated < 30
        assert result["patch"][-1]["value"] is True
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
    respx.get("http://caddy.test/config/").respond(json={"routes": ["a" * (2 * 1024 * 1024)]})
    client = CaddyAdminClient("http://caddy.test")
    with pytest.raises(ValueError, match="size limit"):
        client.patch_config("routes/0", "another", method="POST")


@respx.mock
def test_load_preview_distinguishes_boolean_from_number(monkeypatch):
    monkeypatch.delenv("CADDY_ENABLE_LOCAL_VALIDATION", raising=False)
    respx.get("http://caddy.test/config/").respond(json={"items": [True]})
    client = CaddyAdminClient("http://caddy.test")
    assert client.load_config({"items": [1]})["changes"]["changed"] == ["items"]


@pytest.mark.parametrize(("suffix", "value", "rule"), [
    ("trusted_proxies", {"source": "static", "ranges": ["0:0:0:0:0:0:0:0/0"]}, "CADDY004"),
    ("routes/0/handle/0/transport", {"tls": {"insecure_skip_verify": True}}, "CADDY002"),
    ("routes/0/handle/0/transport/tls/insecure_skip_verify", True, "CADDY002"),
    ("/admin/listen", "0.0.0.0:2019", "CADDY001"),
])
@respx.mock
def test_patch_preview_detects_new_policy_findings_in_context(suffix, value, rule):
    server = {
        "trusted_proxies": {"source": "static", "ranges": []},
        "routes": [{"handle": [
            {"handler": "reverse_proxy", "transport": {"tls": {"insecure_skip_verify": False}}},
            {"handler": "file_server", "browse": {}},
        ]}],
    }
    root = {"admin": {"listen": "localhost:2019"}, "apps": {"http": {"servers": {"s": server}}}}
    snapshot = respx.get("http://caddy.test/config/").respond(json=root, headers={"ETag": '"/config/ revision"'})
    path = suffix[1:] if suffix.startswith("/") else f"apps/http/servers/s/{suffix}"
    preview = CaddyAdminClient("http://caddy.test").patch_config(path, value)
    assert [finding["rule_id"] for finding in preview["new_findings"]] == [rule]
    assert preview["policy_findings"] == preview["new_findings"]
    assert snapshot.call_count == 1


@pytest.mark.parametrize("method", ["PATCH", "PUT", "DELETE", "POST"])
@pytest.mark.parametrize("dry_run", [True, False])
@respx.mock
def test_rejects_trailing_ellipsis_outside_bulk_append(method, dry_run):
    with pytest.raises(ValueError, match="trailing"):
        CaddyAdminClient("http://caddy.test").patch_config(
            "routes/0/handle/%2e%2e%2e", {}, method=method, dry_run=dry_run,
        )
    assert not respx.calls


@respx.mock
def test_bulk_append_checks_target_and_guards_apply():
    root = respx.get("http://caddy.test/config/")
    route = respx.post("http://caddy.test/config/routes/...")
    client = CaddyAdminClient("http://caddy.test")
    root.respond(json={"routes": {}}, headers={"ETag": '"/config/ before"'})
    with pytest.raises(ValueError, match="existing array"):
        client.patch_config("routes/...", [1], method="POST", dry_run=False)
    assert not route.called
    tag = '"/config/ revision"'
    root.respond(json={"routes": []}, headers={"ETag": tag})
    route.respond(200)
    client.patch_config("routes/...", [1], method="POST", dry_run=False)
    assert route.calls.last.request.headers["If-Match"] == tag


@pytest.mark.parametrize(("error", "message"), [
    (httpx.ReadTimeout, "Outcome unknown; re-read config before retrying"),
    (httpx.ConnectError, "was unreachable"),
])
def test_mutation_transport_failure_reports_outcome(monkeypatch, error, message):
    def fail(request):
        if request.method == "GET":
            return httpx.Response(200, json={}, headers={"ETag": '"/config/ revision"'})
        assert request.method == "POST"
        raise error("timed out", request=request)

    client = CaddyAdminClient("http://caddy.test")
    client.close()
    with httpx.Client(base_url=client.admin_url, transport=httpx.MockTransport(fail)) as transport:
        monkeypatch.setattr(client, "_http", transport)
        with pytest.raises(CaddyAPIError, match=message):
            client.patch_config("routes", {}, method="POST", dry_run=False)


@pytest.mark.parametrize("response", [
    {"content": b"x" * 129},
    {"content": b"x", "headers": {"Content-Encoding": "gzip"}},
    {"content": b"<html>"},
    {"json": {"unexpected": True}},
])
@respx.mock
def test_unusable_successful_mutation_response_is_ambiguous(monkeypatch, response):
    monkeypatch.setattr("caddy_mcp.client.MAX_RESPONSE_BYTES", 128)
    respx.post("http://caddy.test/load").respond(200, **response)
    with pytest.raises(CaddyAPIError, match="Outcome unknown; re-read config") as exc:
        CaddyAdminClient("http://caddy.test").load_config({}, dry_run=False, allow_admin_change=True)
    assert exc.value.outcome_unknown
    assert exc.value.status_code == 200


@pytest.mark.parametrize("dry_run", [True, False])
@respx.mock
def test_patch_rejects_excessive_resulting_depth(dry_run):
    tag = '"/config/ revision"'
    respx.get("http://caddy.test/config/").respond(json={}, headers={"ETag": tag})
    value = {}
    for _ in range(62):
        value = {"child": value}
    route = respx.put("http://caddy.test/config/a/b/c").respond(200)
    with pytest.raises(ValueError, match="nesting limit"):
        CaddyAdminClient("http://caddy.test").patch_config("a/b/c", value, method="PUT", dry_run=dry_run)
    assert not route.called


def test_fleet_truncates_and_detects_drift_even_when_reports_are_skipped():
    from caddy_mcp.validation import MAX_PREVIEW_BYTES, bounded_json

    desired = {"a": "x" * 300_000}
    snapshots = {str(index).zfill(2): {} for index in range(15)}
    snapshots["last"] = desired
    result = diff_fleet(desired, snapshots)
    assert result["drifted"] == sorted(snapshots.keys() - {"last"})
    assert result["instances"]["00"]["patch"] == [{"op": "add", "path": "/a", "value": desired["a"]}]
    assert result["instances"]["13"] == {"patch": [], "truncated": True}
    assert result["instances"]["14"] == result["instances"]["last"] == {
        "patch": [], "truncated": True, "skipped": True,
    }
    bounded_json(result, limit=MAX_PREVIEW_BYTES)


def test_diff_only_formats_pointers_for_changes(monkeypatch):
    from caddy_mcp import client

    original = client._pointer
    paths = []

    def record(parts):
        paths.append(parts)
        return original(parts)

    monkeypatch.setattr(client, "_pointer", record)
    before = {"~/" * 1000: [0] * 999 + [1]}
    after = {"~/" * 1000: [0] * 999 + [2]}
    assert list(client._diff(before, after)) == [{"op": "replace", "path": "/" + "~0~1" * 1000 + "/999", "value": 2}]
    assert paths == [("~/" * 1000, "999")]


@respx.mock
def test_inventory_includes_dynamic_upstreams_in_error_and_named_routes():
    dynamic = {"source": "srv", "name": "service.example.test"}
    route = {"handle": [{"handler": "reverse_proxy", "dynamic_upstreams": dynamic}]}
    config = {"apps": {"http": {"servers": {"demo": {
        "errors": {"routes": [route]}, "named_routes": {"backend": route},
    }}}}}
    respx.get("http://caddy.test/config/").respond(json=config)
    errors, named = CaddyAdminClient("http://caddy.test").reverse_proxy_upstreams()
    assert errors == {
        "server": "demo", "route_index": 0, "hosts": [], "upstreams": [],
        "source": "errors", "dynamic_upstreams": dynamic,
    }
    assert named == {
        **errors, "source": "named_routes", "route_index": None, "route_name": "backend",
    }


@respx.mock
def test_load_preview_new_findings_exclude_existing_ones():
    from caddy_mcp.policy import policy_findings

    noisy = {"apps": {"http": {"servers": {"s": {"routes": [{"handle": [{"handler": "file_server"}]}]}}}}}
    existing = policy_findings(noisy)
    assert existing, "fixture must trigger an existing finding"
    respx.get("http://caddy.test/config/").mock(return_value=httpx.Response(200, json=noisy, headers={"Etag": '"/config/ 1"'}))
    result = CaddyAdminClient("http://caddy.test").load_config(noisy)
    assert result["policy_findings"] == existing and result["new_findings"] == []


def test_inventory_rejects_non_dict_shapes():
    for servers in ({"s": "x"}, {"s": {"routes": ["x"]}}):
        with respx.mock:
            respx.get("http://caddy.test/config/").mock(return_value=httpx.Response(
                200, json={"apps": {"http": {"servers": servers}}}))
            with pytest.raises(CaddyAPIError):
                CaddyAdminClient("http://caddy.test").reverse_proxy_upstreams()
