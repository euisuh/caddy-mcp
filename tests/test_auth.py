import anyio
from starlette.responses import JSONResponse

from caddy_mcp.server import get_sse_middleware


async def ok_app(scope, receive, send):
    await JSONResponse({"ok": True})(scope, receive, send)


def build(middleware):
    app = ok_app
    for item in reversed(middleware):
        app = item.cls(app, **item.kwargs)
    return app


def status(app, path="/sse", headers=None, method="GET"):
    messages = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    anyio.run(app, {"type": "http", "method": method, "path": path, "headers": headers if headers is not None else [(b"host", b"localhost:8000")]}, receive, send)
    return next(m["status"] for m in messages if m["type"] == "http.response.start")


def test_no_token_means_open_but_healthz_exists(monkeypatch):
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    app = build(get_sse_middleware())
    assert status(app) == 200 and status(app, "/healthz") == 200


def test_token_required_except_healthz(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "s3cret")
    app = build(get_sse_middleware())
    assert status(app) == 401
    assert status(app, headers=[(b"host", b"localhost:8000"), (b"authorization", b"Bearer wrong")]) == 401
    assert status(app, headers=[(b"host", b"localhost:8000"), (b"authorization", b"Bearer s3cret")]) == 200
    assert status(app, "/healthz") == 200


def test_messages_post_rejects_malformed_auth(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "s3cret")
    app = build(get_sse_middleware())
    assert status(app, "/messages/", [(b"host", b"localhost:8000"), (b"authorization", b"Bearer \xff")], method="POST") == 401
    assert status(app, "/messages/", [(b"host", b"localhost:8000"), (b"authorization", b"Bearer s3cret")], method="POST") == 200


def test_host_and_origin_allowlist(monkeypatch):
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", " proxy.test, proxy-alt.test:9443 ")
    app = build(get_sse_middleware(8001))
    assert status(app, headers=[(b"host", b"[::1]:8001"), (b"origin", b"http://localhost:8001")]) == 200
    assert status(app, headers=[(b"host", b"proxy.test"), (b"origin", b"https://proxy-alt.test:9443")]) == 200
    assert status(app, headers=[(b"host", b"localhost:8000")]) == 403
    assert status(app, headers=[(b"host", b"localhost:8001"), (b"host", b"localhost:8001")]) == 403
    assert status(app, headers=[(b"host", b"proxy.test"), (b"origin", b"null")]) == 403
    assert status(app, headers=[]) == 403


def test_bearer_scheme_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "s3cret")
    app = build(get_sse_middleware())
    for value in (b"bearer s3cret", b"BEARER s3cret"):
        assert status(app, headers=[(b"host", b"localhost:8000"), (b"authorization", value)]) == 200
    for value in (b"Bearer S3cret", b"Basic s3cret", b"s3cret", b"Bearer  s3cret"):
        assert status(app, headers=[(b"host", b"localhost:8000"), (b"authorization", value)]) == 401


def test_healthz_skips_host_check(monkeypatch):
    monkeypatch.setenv("MCP_BEARER_TOKEN", "s3cret")
    app = build(get_sse_middleware())
    assert status(app, "/healthz", [(b"host", b"10.1.2.3:8000")]) == 200
    assert status(app, "/sse", [(b"host", b"10.1.2.3:8000")]) == 403
