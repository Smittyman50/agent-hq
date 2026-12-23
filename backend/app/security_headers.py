"""Browser security headers on everything the app serves (audit FS2).

The Content-Security-Policy is a backstop for the one place untrusted text reaches the UI:
agent replies, which often carry text copied from web pages, rendered by
frontend/src/app/markdown.ts (marked, then DOMPurify). If the sanitizer ever let something
through, the policy still stops it from running script, loading from or sending to another
site, or framing the app:

- scripts only from this site, no inline script or eval (the Angular build is plain
  <script src> files; its critical-CSS inlining, which needs an inline script, is off in
  frontend/angular.json for this reason)
- styles from this site plus inline styles, which Angular's component styles and the
  sign-in QR code use
- images from this site, data: and blob: URLs; sound from this site and blob: URLs (replies
  read aloud); fetches and WebSockets to this site only
- frames: only this site, and the agent desktops' viewers, which Caddy serves on a port of
  their own (AHQ_VIEWER_PORT): /desktops/… here redirects there
- nobody else may frame the app (frame-ancestors, plus X-Frame-Options for old browsers)

A response that sets its own policy keeps it: attachment downloads are sandboxed more
tightly (api/attachments.py). Agent desktops are proxied by Caddy straight to their own
containers and never pass through here. HSTS is set by Caddy, since only it serves HTTPS.
"""

from __future__ import annotations

import re

from .config import settings

CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "media-src 'self' blob:",
    "connect-src 'self'",
    "frame-src 'self'",
    "frame-ancestors 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
))

_HOST = re.compile(r"^([A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(:\d+)?$")


def policy(host: str) -> str:
    """The policy for a page on this host: its desktop viewers may be framed too."""
    m = _HOST.match(host)
    if m is None:  # never put an odd Host header into the policy
        return CSP
    return CSP.replace("frame-src 'self'", f"frame-src 'self' https://{m.group(1)}:{settings.viewer_port}")


HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-frame-options", b"SAMEORIGIN"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
)


class SecurityHeaders:
    """Pure ASGI: adds the policy and HEADERS to every HTTP response that doesn't already set them."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                have = {k.lower() for k, _ in message.get("headers", [])}
                host = next((v for k, v in scope.get("headers") or () if k == b"host"), b"").decode("latin-1")
                extra = [(k, v) for k, v in ((b"content-security-policy", policy(host).encode()), *HEADERS)
                         if k not in have]
                if extra:
                    message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        await self.app(scope, receive, send_with_headers)
