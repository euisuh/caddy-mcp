from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from caddy_mcp.validation import MAX_CONFIG_BYTES

# Allow JSON-RPC envelopes and escaped representations of a 1 MiB config.
MAX_REQUEST_BYTES = 8 * MAX_CONFIG_BYTES


class RequestBodyLimitMiddleware:
    """Reject oversized MCP POST bodies before the transport reads them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return

        too_large = JSONResponse({"error": "Request body exceeds the 8 MiB limit"}, status_code=413)
        declared = Headers(scope=scope).get("content-length", "").lstrip("0")
        limit = str(MAX_REQUEST_BYTES)
        if declared.isascii() and declared.isdecimal() and (len(declared), declared) > (len(limit), limit):
            await too_large(scope, receive, send)
            return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_REQUEST_BYTES:
                await too_large(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body", False):
                break

        ready = True

        async def replay() -> Message:
            nonlocal ready
            if ready:
                ready = False
                payload = bytes(body)
                body.clear()
                return {"type": "http.request", "body": payload}
            return await receive()

        await self.app(scope, replay, send)
