"""The token check in front of Playwright MCP, which has none of its own.

Playwright MCP listens on 127.0.0.1:8932, inside the desktop only. This passes :8931 on to it
for callers that send the desktop's bearer token (Agent HQ), and refuses the rest, so another
container can't drive the desktop's browser and the sites it is signed in to. Responses are
streamed, so MCP's event streams arrive as they're sent.
"""

from __future__ import annotations

import os

import httpx
import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from tool_token import take_token, token_middleware

# About this connection, not the message; Host and the length are set again for the next one.
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "host", "content-length"}


def build(upstream: str, token: str) -> Starlette:
    # No read timeout: a tool call takes as long as its page does, and an event stream stays open.
    client = httpx.AsyncClient(base_url=upstream, trust_env=False,
                               timeout=httpx.Timeout(None, connect=5),
                               limits=httpx.Limits(max_connections=None))

    async def forward(request: Request) -> Response:
        headers = [(k, v) for k, v in request.headers.items() if k not in HOP and k != "authorization"]
        req = client.build_request(request.method, httpx.URL(path=request.url.path, query=request.url.query.encode()),
                                   headers=headers, content=await request.body())
        try:
            r = await client.send(req, stream=True)
        except httpx.TransportError:
            return PlainTextResponse("The desktop's browser isn't ready yet. Try again in a few seconds.\n", 503)

        async def body():
            try:
                async for chunk in r.aiter_raw():
                    yield chunk
            finally:
                await r.aclose()

        out = StreamingResponse(body(), status_code=r.status_code)
        out.raw_headers = [(k.lower(), v) for k, v in r.headers.raw if k.lower().decode() not in HOP]
        return out

    return Starlette(routes=[Route("/{path:path}", forward, methods=["GET", "POST", "DELETE", "OPTIONS"])],
                     middleware=token_middleware(token))


if __name__ == "__main__":
    uvicorn.run(build(os.environ.get("PLAYWRIGHT_UPSTREAM", "http://127.0.0.1:8932"), take_token()),
                host="0.0.0.0", port=int(os.environ.get("PLAYWRIGHT_PROXY_PORT", "8931")),
                log_level="warning")
