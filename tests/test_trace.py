import pytest

from caddy_mcp.client import CaddyAPIError
from caddy_mcp.trace import trace_request

PROXY_A = {"handler": "reverse_proxy", "upstreams": [{"dial": "a:80"}]}
PROXY_B = {"handler": "reverse_proxy", "upstreams": [{"dial": "b:80"}]}
CONFIG = {"apps": {"http": {"servers": {"s": {"listen": [":80"], "routes": [
    {"match": [{"host": ["example.com"], "path": ["/api/*"]}], "handle": [PROXY_A], "terminal": True},
    {"match": [{"host": ["*.example.com"], "not": [{"path": ["/admin*"]}]}], "handle": [
        {"handler": "subroute", "routes": [
            {"match": [{"method": ["POST"]}], "handle": [PROXY_B], "terminal": True},
            {"handle": [{"handler": "static_response", "status_code": 204}]},
        ]}]},
    {"match": [{"remote_ip": {"ranges": ["10.0.0.0/8"]}, "header": {"X-Env": ["st*"]}}], "handle": [PROXY_B]},
    {"match": [{"expression": "{path} == '/x'"}], "handle": [PROXY_A]},
]}}}}}


def trace(**kw):
    kw.setdefault("path", "/")
    kw.setdefault("host", "example.com")
    return trace_request(CONFIG, **kw)["servers"][0]


def test_first_terminal_route_wins():
    r = trace(path="/api/v1", host="EXAMPLE.com:80")
    assert r["matched_routes"] == [[0]] and r["upstreams"] == [{"dial": "a:80"}]


def test_not_and_subroute_terminal():
    r = trace(host="x.example.com", path="/app", method="POST")
    assert r["matched_routes"] == [[1], [1, 0]] and r["upstreams"] == [{"dial": "b:80"}]
    assert trace(host="x.example.com", path="/app")["handlers"][-1]["status_code"] == 204
    assert trace(host="x.example.com", path="/admin/x")["matched_routes"] == []


def test_remote_ip_and_header():
    hit = trace(host="other.test", remote_ip="10.2.3.4", headers={"x-env": "staging"})
    assert hit["matched_routes"] == [[2]]
    assert trace(host="other.test", remote_ip="11.2.3.4", headers={"x-env": "staging"})["matched_routes"] == []
    assert trace(host="other.test", remote_ip="10.2.3.4")["matched_routes"] == []


def test_unsupported_matcher_marks_incomplete():
    r = trace(host="other.test", path="/x", remote_ip="11.2.3.4", headers={"a": "b"})
    assert r["complete"] is False and r["unsupported"] == ["expression"]


def test_bad_input():
    with pytest.raises(ValueError):
        trace_request(CONFIG, "h", "/", remote_ip="nope")
    with pytest.raises(ValueError):
        trace_request(CONFIG, "h", "/", server="missing")


def _cfg(*routes):
    return {"apps": {"http": {"servers": {"s": {"routes": list(routes)}}}}}


def _t(cfg, **kw):
    kw.setdefault("host", "example.com")
    kw.setdefault("path", "/")
    return trace_request(cfg, **kw)["servers"][0]


def test_group_first_match_only():
    cfg = _cfg(
        {"group": "g0", "match": [{"path": ["/api/*"]}], "handle": [PROXY_A]},
        {"group": "g0", "handle": [PROXY_B]},
    )
    r = _t(cfg, path="/api/x")
    assert r["upstreams"] == [{"dial": "a:80"}] and r["matched_routes"] == [[0]]
    assert _t(cfg, path="/other")["upstreams"] == [{"dial": "b:80"}]


def test_responder_stops_trace():
    r = _t(_cfg({"handle": [PROXY_A]}, {"handle": [PROXY_B]}))
    assert r["upstreams"] == [{"dial": "a:80"}] and r["matched_routes"] == [[0]]


def test_header_null_and_empty():
    exists = _cfg({"match": [{"header": {"X-A": []}}], "handle": [PROXY_A]})
    assert _t(exists, headers={"X-A": "1"})["matched_routes"] == [[0]]
    assert _t(exists, headers={"X-B": "1"})["matched_routes"] == []
    absent = _cfg({"match": [{"header": {"X-A": None}}], "handle": [PROXY_A]})
    assert _t(absent, headers={"X-B": "1"})["matched_routes"] == [[0]]
    assert _t(absent, headers={"X-A": "1"})["matched_routes"] == []


def test_missing_inputs_flagged():
    cfg = _cfg({"match": [{"remote_ip": {"ranges": ["10.0.0.0/8"]}}], "handle": [PROXY_A]},
               {"match": [{"header": {"X-A": ["1"]}}], "handle": [PROXY_B]})
    r = _t(cfg)
    assert r["complete"] is False
    assert r["unsupported"] == ["header (not supplied)", "remote_ip (not supplied)"]


def test_path_contains_and_glob_chars():
    def hit(pattern, path):
        return bool(_t(_cfg({"match": [{"path": [pattern]}], "handle": [PROXY_A]}), path=path)["matched_routes"])
    assert hit("*foo*", "/a/foo/b") and not hit("*foo*", "/a/bar")
    assert hit("/a?c", "/abc") and not hit("/a?c", "/a/c")
    assert hit("/[ab]x", "/bx") and not hit("/[^ab]x", "/bx")


def test_ipv6_host_and_bad_servers():
    cfg = _cfg({"match": [{"host": ["::1"]}], "handle": [PROXY_A]})
    assert _t(cfg, host="[::1]:8443")["matched_routes"] == [[0]]
    with pytest.raises(CaddyAPIError):
        trace_request({"apps": {"http": {"servers": [1]}}}, "h", "/")
    with pytest.raises(CaddyAPIError):
        trace_request({"apps": {"http": {"servers": {"s": 1}}}}, "h", "/")


def test_inner_terminal_ends_whole_request():  # verified against live Caddy 2.11
    sub = {"handler": "subroute", "routes": [{"handle": [{"handler": "headers"}], "terminal": True}]}
    r = _t(_cfg({"handle": [sub, {"handler": "static_response"}]}))
    assert [h["handler"] for h in r["handlers"]] == ["subroute", "headers"]


def test_templates_and_pass_thru_are_not_responders():
    r = _t(_cfg({"handle": [{"handler": "templates"}, {"handler": "file_server"}]}))
    assert [h["handler"] for h in r["handlers"]] == ["templates", "file_server"]
    r = _t(_cfg({"handle": [{"handler": "file_server", "pass_thru": True}, PROXY_A]}))
    assert [h["handler"] for h in r["handlers"]] == ["file_server", "reverse_proxy"]


def test_matched_routes_preorder():
    sub = {"handler": "subroute", "routes": [{"handle": [PROXY_A]}]}
    assert _t(_cfg({"handle": [sub]}))["matched_routes"] == [[0], [0, 0]]


def test_supported_matcher_rules_out_before_unsupported():
    cfg = _cfg({"match": [{"file": {}, "path": ["/php/*"]}], "handle": [PROXY_A]})
    r = _t(cfg, path="/other")
    assert r["complete"] is True and r["unsupported"] == []
    r = _t(cfg, path="/php/x")
    assert r["complete"] is False and r["unsupported"] == ["file"]


def test_query_string_and_escapes_ignored_in_path():
    cfg = _cfg({"match": [{"path": ["/a b"]}], "handle": [PROXY_A]})
    assert _t(cfg, path="/a%20b?x=1")["matched_routes"] == [[0]]


def test_unmodelled_handlers_mark_incomplete_and_invoke_is_followed():
    r = _t(_cfg({"handle": [{"handler": "authentication"}, PROXY_A]}))
    assert r["complete"] is False
    assert _t(_cfg({"handle": [{"handler": "metrics"}, PROXY_A]}))["upstreams"] is None
    cfg = _cfg({"handle": [{"handler": "invoke", "name": "n"}, PROXY_B]})
    srv = cfg["apps"]["http"]["servers"]["s"]
    srv["named_routes"] = {"n": {"handle": [{"handler": "headers"}, PROXY_A]}}
    r = _t(cfg)
    assert r["complete"] and r["upstreams"] == PROXY_A["upstreams"]
    srv["named_routes"] = {}
    assert _t(cfg)["complete"] is False


def test_prefix_suffix_patterns_are_plain_strings():
    def hit(pattern, path):
        return bool(_t(_cfg({"match": [{"path": [pattern]}], "handle": [PROXY_A]}), path=path)["matched_routes"])
    assert hit("/a?b*", "/a%3Fbc") and not hit("/a?b*", "/axbc")
    assert hit("*[x]", "/p[x]") and not hit("*[x]", "/px")
