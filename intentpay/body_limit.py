"""A bounded ASGI request body, independent of the proxy version."""

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

MAX_BODY = 32 * 1024


class BodyLimit:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        lengths = [value for name, value in scope["headers"] if name == b"content-length"]
        if lengths:
            length = lengths[0].lstrip(b"0") or b"0"
            if len(lengths) != 1 or not lengths[0].isdigit():
                await JSONResponse({"error": "invalid_request"}, 400)(scope, receive, send)
                return
            if len(length) > len(str(MAX_BODY)) or int(length) > MAX_BODY:
                await JSONResponse({"error": "request_too_large"}, 413)(scope, receive, send)
                return

        body = bytearray()
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            if len(body) + len(chunk) > MAX_BODY:
                await JSONResponse({"error": "request_too_large"}, 413)(scope, receive, send)
                return
            body.extend(chunk)
            if not message.get("more_body"):
                break

        consumed = False

        async def replay() -> Message:
            nonlocal consumed
            if consumed:
                return await receive()
            consumed = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, replay, send)
