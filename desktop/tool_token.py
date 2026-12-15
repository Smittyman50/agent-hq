"""The bearer token a desktop's tool servers ask for (docs/security.md): used by desktop_mcp.py
(:8765) and playwright_proxy.py (:8931). workbench/workbench_mcp.py has the same check."""

from __future__ import annotations

import hmac
import os

TOKEN_ENV = "AGENT_HQ_TOOL_TOKEN"


def take_token() -> str:
    """The token from the environment, taken out of it so the programs started here (the
    agent's shell included) don't inherit it and it doesn't turn up in their output."""
    return os.environ.pop(TOKEN_ENV, "").strip()


class BearerToken:
    """ASGI middleware: answer 401 to any HTTP request without "Authorization: Bearer <token>".
    Agent HQ makes the token, gives it to this container and sends it with every call, so nothing
    else that can reach the container (another desktop, workbench or package server) can call
    these tools and get around your approvals. Pure ASGI, so MCP's streamed responses pass
    through untouched."""

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.want = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        got = next((v for k, v in scope.get("headers") or () if k == b"authorization"), b"")
        if scope["type"] == "http" and hmac.compare_digest(got, self.want):
            return await self.app(scope, receive, send)
        peer = (scope.get("client") or ("", 0))[0]
        print(f"refused a call from {peer}: {'wrong token' if got else 'no token'}", flush=True)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        await send({"type": "http.response.start", "status": 401,
                    "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
        await send({"type": "http.response.body", "body": b"This tool server needs its bearer token.\n"})


def token_middleware(token: str) -> list:
    """The middleware for mcp.run(). No token: no check, with a warning (a container you run
    yourself, or one made before tokens: Recreate it under Settings -> Resources)."""
    from starlette.middleware import Middleware

    if token:
        return [Middleware(BearerToken, token=token)]
    print(f"warning: {TOKEN_ENV} isn't set, so anything that can reach this server can call its tools", flush=True)
    return []
