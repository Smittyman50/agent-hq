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
- images from this site, data: and blob: URLs; fetches and WebSockets to this site only
- frames: only this site (the agent desktop viewer is /desktops/…, served through Caddy)
- nobody else may frame the app (frame-ancestors, plus X-Frame-Options for old browsers)

A response that sets its own policy keeps it: attachment downloads are sandboxed more
tightly (api/attachments.py). Agent desktops are proxied by Caddy straight to their own
containers and never pass through here. HSTS is set by Caddy, since only it serves HTTPS.
"""

from __future__ import annotations

CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "connect-src 'self'",
    "frame-src 'self'",
    "frame-ancestors 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
))

HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"content-security-policy", CSP.encode()),
    (b"x-frame-options", b"SAMEORIGIN"),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"same-origin"),
)


class SecurityHeaders:
    """Pure ASGI: adds HEADERS to every HTTP response that doesn't already set them."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                have = {k.lower() for k, _ in message.get("headers", [])}
                extra = [(k, v) for k, v in HEADERS if k not in have]
                if extra:
                    message = {**message, "headers": [*message.get("headers", []), *extra]}
            await send(message)

        await self.app(scope, receive, send_with_headers)
