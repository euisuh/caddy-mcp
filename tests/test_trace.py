import pytest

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
    assert r["matched_routes"] == [[1, 0]] and r["upstreams"] == [{"dial": "b:80"}]
    assert trace(host="x.example.com", path="/app")["handlers"][-1]["status_code"] == 204
    assert trace(host="x.example.com", path="/admin/x")["matched_routes"] == []


def test_remote_ip_and_header():
    hit = trace(host="other.test", remote_ip="10.2.3.4", headers={"x-env": "staging"})
    assert hit["matched_routes"] == [[2]]
    assert trace(host="other.test", remote_ip="11.2.3.4", headers={"x-env": "staging"})["matched_routes"] == []
    assert trace(host="other.test", remote_ip="10.2.3.4")["matched_routes"] == []


def test_unsupported_matcher_marks_incomplete():
    r = trace(host="other.test", path="/x")
    assert r["complete"] is False and r["unsupported"] == ["expression"]


def test_bad_input():
    with pytest.raises(ValueError):
        trace_request(CONFIG, "h", "/", remote_ip="nope")
    with pytest.raises(ValueError):
        trace_request(CONFIG, "h", "/", server="missing")
