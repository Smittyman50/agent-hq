from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
from sqlmodel import select
from starlette.routing import WebSocketRoute

from app import auth, db
from app.api.auth import PUBLIC
from app.main import create_app
from app.models import ApiToken, AuthEvent, AuthSession, User

from .test_resources import docker  # noqa: F401  (the fake Docker's fixture)

PW = "correct horse battery"


def _client(hq, **kw):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=hq.app), base_url="http://test", **kw)


def _events(kind=None):
    with db.session() as s:
        rows = s.exec(select(AuthEvent).order_by(AuthEvent.at)).all()
    return [e for e in rows if kind is None or e.kind == kind]


async def test_everything_needs_sign_in_except_the_basics(hq):
    for path in ("/api/agents", "/api/threads", "/api/usage", "/api/auth/tokens"):
        assert (await hq.anon.get(path)).status_code == 401, path
    assert (await hq.anon.post("/api/agents", json={})).status_code == 401
    assert (await hq.anon.get("/api/health")).status_code == 200
    st = (await hq.anon.get("/api/auth/status")).json()
    assert st == {"setup_required": False, "user": None}
    assert (await hq.http.get("/api/auth/status")).json()["user"]["username"] == "tester"


# Routes outside /api and /ws, which the sign-in middleware doesn't cover. Each must check
# its callers itself (webhooks check their sender) or serve nothing private. FastAPI's own
# API docs are public too.
OUTSIDE_API = {"/hooks/{name}", "/{path:path}", "/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"}


def _all_routes(routes, prefix=""):
    """Every route, including those in included routers (newer FastAPI keeps them nested)."""
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            ctx = getattr(r, "include_context", None)
            yield from _all_routes(inner.routes, prefix + (getattr(ctx, "prefix", "") or ""))
        elif getattr(r, "path", None) is not None:
            yield prefix + r.path, r


async def test_every_api_route_needs_sign_in(hq):
    """Sweep every route the app has, so a new router can't be added unprotected."""
    checked = 0
    for path, route in _all_routes(hq.app.routes):
        if not (path.startswith("/api/") or path.startswith("/ws/")):
            assert path in OUTSIDE_API, f"{path} is outside /api and /ws: does it check its callers?"
            continue
        if path in PUBLIC:
            continue
        url = re.sub(r"\{[^}]+\}", "x", path)
        # A WebSocket route is refused at the HTTP level too; OPTIONS is CORS preflight.
        methods = {"GET"} if isinstance(route, WebSocketRoute) else (route.methods or {"GET"}) - {"HEAD", "OPTIONS"}
        for method in methods:
            r = await hq.anon.request(method, url)
            assert r.status_code == 401, f"{method} {path} answered {r.status_code} without sign-in"
            checked += 1
    assert checked > 100, f"only {checked} routes checked: is the sweep still finding them?"


async def test_web_app_never_serves_files_outside_its_folder(tmp_path):
    static = tmp_path / "static"
    (static / "assets").mkdir(parents=True)
    (static / "index.html").write_text("the web app")
    (static / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "secret.env").write_text("AHQ_SECRET_KEY=leaked")
    (static / "link.env").symlink_to(tmp_path / "secret.env")
    app = create_app(lifespan_=None, static_dir=static)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/assets/app.js")).text == "console.log(1)"
        assert (await c.get("/chat/some-thread")).text == "the web app"  # the router's paths
        for raw in ("/%2e%2e/secret.env", "/assets/%2e%2e/%2e%2e/secret.env",
                    "/..%2fsecret.env", "/%2e%2e%2fsecret.env", "/link.env"):
            r = await c.get(raw)
            assert r.status_code == 200 and r.text == "the web app", raw


async def test_security_headers_on_the_web_app_and_api(tmp_path, hq):
    """FS2: a Content-Security-Policy (no inline or outside script, no framing by other
    sites) on every response, as a backstop to the markdown sanitizer."""
    from app.security_headers import CSP, policy

    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("the web app")
    app = create_app(lifespan_=None, static_dir=static)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        for r in (await c.get("/"), await c.get("/chat/x"), await c.get("/api/agents")):  # page, route, 401
            assert r.headers["content-security-policy"] == policy("test")
            assert r.headers["x-frame-options"] == "SAMEORIGIN"
            assert r.headers["x-content-type-options"] == "nosniff"
    assert "script-src 'self';" in CSP and "frame-ancestors 'self'" in CSP and "unsafe-eval" not in CSP
    assert (await hq.http.get("/api/agents")).headers["content-security-policy"] == policy("test")
    # The one other thing a page may frame: this host's desktop viewers, on their own port.
    for host in ("agent-hq.home.arpa", "agent-hq.home.arpa:443"):
        assert "; frame-src 'self' https://agent-hq.home.arpa:8443; " in policy(host)
    for odd in ("", "a b", "x; script-src *", "evil.example/"):
        assert policy(odd) == CSP


def test_the_web_app_build_has_no_inline_script():
    """Angular's critical-CSS inlining adds an inline <script> that the policy blocks, which
    would leave the app unstyled. It must stay off in production builds."""
    angular = Path(__file__).resolve().parents[2] / "frontend" / "angular.json"
    prod = json.loads(angular.read_text())["projects"]["frontend"]["architect"]["build"]["configurations"]["production"]
    assert prod["optimization"]["styles"]["inlineCritical"] is False


async def test_unknown_api_paths_are_404_not_the_web_app(hq):
    assert (await hq.http.get("/api/nope")).status_code == 404


async def test_first_account_needs_the_setup_code(hq):
    # A fresh install: no accounts. Sessions and API tokens go first, since they belong to
    # an account (Postgres enforces those foreign keys; SQLite by default doesn't).
    with db.session() as s:
        for model in (AuthSession, ApiToken, User):
            for row in s.exec(select(model)).all():
                s.delete(row)
            s.flush()
        s.commit()
    code = auth.ensure_setup_code()
    assert (await hq.anon.get("/api/auth/status")).json()["setup_required"] is True
    async with _client(hq) as c:
        bad = await c.post("/api/auth/setup", json={"code": "000000-000000-000000", "username": "mike", "password": PW})
        assert bad.status_code == 403
        weak = await c.post("/api/auth/setup", json={"code": code, "username": "mike", "password": "short"})
        assert weak.status_code == 422
        ok = await c.post("/api/auth/setup", json={"code": code, "username": "mike", "password": PW})
        assert ok.status_code == 200 and ok.json()["user"]["username"] == "mike"
        assert "httponly" in ok.headers["set-cookie"].lower()
        assert (await c.get("/api/agents")).status_code == 200  # signed in by the cookie
        again = await c.post("/api/auth/setup", json={"code": code, "username": "eve", "password": PW})
        assert again.status_code == 409
    assert [e.kind for e in _events()] == ["setup_failed", "setup"]


async def test_login_logout_and_cookie_session(hq):
    async with _client(hq) as c:
        assert (await c.post("/api/auth/login", json={"username": "tester", "password": "nope-nope-nope"})).status_code == 401
        r = await c.post("/api/auth/login", json={"username": "TESTER", "password": PW})
        assert r.status_code == 200
        assert (await c.get("/api/agents")).status_code == 200
        sessions = (await c.get("/api/auth/sessions")).json()
        assert len(sessions) == 1 and sessions[0]["current"] and sessions[0]["ip"] == "127.0.0.1"
        await c.post("/api/auth/logout")
        assert (await c.get("/api/agents")).status_code == 401
    assert [e.kind for e in _events()] == ["login_failed", "login", "logout"]


async def test_cookie_writes_from_another_site_are_refused(hq):
    async with _client(hq) as c:
        await c.post("/api/auth/login", json={"username": "tester", "password": PW})
        evil = await c.post("/api/agents", json={"name": "X", "model": "fake:worker"},
                            headers={"Origin": "http://evil.example"})
        assert evil.status_code == 403
        same = await c.post("/api/agents", json={"name": "X", "model": "fake:worker"},
                            headers={"Origin": "http://test"})
        assert same.status_code == 201
        # Reads aren't affected.
        assert (await c.get("/api/agents", headers={"Origin": "http://evil.example"})).status_code == 200


async def test_lockout_after_repeated_failures(hq):
    async with _client(hq) as c:
        for _ in range(5):
            assert (await c.post("/api/auth/login", json={"username": "tester", "password": "wrong-password"})).status_code == 401
        r = await c.post("/api/auth/login", json={"username": "tester", "password": PW})
        assert r.status_code == 429  # even the right password, until the lock expires
    assert len(_events("lockout")) == 1 and len(_events("login_blocked")) == 1


async def test_two_factor(hq):
    async with _client(hq) as c:
        await c.post("/api/auth/login", json={"username": "tester", "password": PW})
        setup = (await c.post("/api/auth/totp/setup")).json()
        assert setup["uri"].startswith("otpauth://totp/Agent%20HQ:tester?") and "<svg" in setup["qr_svg"]
        assert (await c.post("/api/auth/totp/enable", json={"code": "000000"})).status_code == 422
        r = await c.post("/api/auth/totp/enable", json={"code": auth.totp_now(setup["secret"])})
        assert r.status_code == 200
        await c.post("/api/auth/logout")
        first = (await c.post("/api/auth/login", json={"username": "tester", "password": PW})).json()
        assert first == {"totp_required": True}
        assert (await c.get("/api/agents")).status_code == 401
        bad = await c.post("/api/auth/login", json={"username": "tester", "password": PW, "totp": "123456"})
        assert bad.status_code == 401
        ok = await c.post("/api/auth/login", json={"username": "tester", "password": PW,
                                                   "totp": auth.totp_now(setup["secret"])})
        assert ok.status_code == 200 and ok.json()["user"]["totp_enabled"]
    assert auth.check_totp(setup["secret"], auth.totp_now(setup["secret"], 1_000_000), at=1_000_030)


async def test_api_tokens(hq):
    async with _client(hq) as c:
        await c.post("/api/auth/login", json={"username": "tester", "password": PW})
        made = (await c.post("/api/auth/tokens", json={"name": "Home Assistant", "days": 30})).json()
        raw = made["token"]
        assert raw.startswith(made["prefix"] + "_")
        listed = (await c.get("/api/auth/tokens")).json()
        assert "token" not in listed[0] and {t["name"] for t in listed} == {"Home Assistant", "tests"}
    async with _client(hq, headers={"Authorization": f"Bearer {raw}"}) as t:
        assert (await t.get("/api/agents")).status_code == 200
        # A token can't make more tokens or change the account.
        assert (await t.post("/api/auth/tokens", json={"name": "x"})).status_code == 403
        assert (await t.post("/api/auth/password", json={"current": PW, "new": "another long one"})).status_code == 403
        await hq.http.delete(f"/api/auth/tokens/{made['id']}")
        assert (await t.get("/api/agents")).status_code == 401
    assert (await hq.anon.get("/api/agents", headers={"Authorization": "Bearer ahq_bogus_x"})).status_code == 401
    kinds = [e.kind for e in _events()]
    assert "token_created" in kinds and "token_revoked" in kinds


async def test_password_change_signs_out_other_browsers(hq):
    async with _client(hq) as a, _client(hq) as b:
        await a.post("/api/auth/login", json={"username": "tester", "password": PW})
        await b.post("/api/auth/login", json={"username": "tester", "password": PW})
        bad = await a.post("/api/auth/password", json={"current": "wrong", "new": "brand new password"})
        assert bad.status_code == 403
        r = await a.post("/api/auth/password", json={"current": PW, "new": "brand new password"})
        assert r.json() == {"ok": True, "signed_out": 1}
        assert (await a.get("/api/agents")).status_code == 200
        assert (await b.get("/api/agents")).status_code == 401


async def test_verify_for_the_https_proxy(hq):
    assert (await hq.anon.get("/api/auth/verify")).status_code == 401
    r = await hq.http.get("/api/auth/verify")
    assert r.status_code == 200 and r.headers["x-ahq-user"] == "tester"
    async with _client(hq) as c:
        await c.post("/api/auth/login", json={"username": "tester", "password": PW})
        assert (await c.get("/api/auth/verify")).status_code == 200
        # Another site opening your desktop (e.g. its WebSocket) with your cookie is refused.
        assert (await c.get("/api/auth/verify", headers={"Origin": "https://evil.example"})).status_code == 403


async def test_verify_signs_you_in_to_a_desktops_viewer(hq, docker):
    import base64

    made = [(await hq.http.post("/api/resources", json={"kind": k})).json() for k in ("desktop", "desktop", "workbench")]
    passwords = []
    for res in made[:2]:
        env = dict(e.split("=", 1) for e in docker.containers[f"ahq-{res['name']}"]["body"]["Env"])
        want = "Basic " + base64.b64encode(f"{env['CUSTOM_USER']}:{env['PASSWORD']}".encode()).decode()
        uri = {"X-Forwarded-Uri": f"/desktops/{res['name']}/api/ws?x=1"}
        r = await hq.http.get("/api/auth/verify", headers=uri)
        assert r.status_code == 200 and r.headers["authorization"] == want
        # Only once you're signed in, and never to another site.
        r = await hq.anon.get("/api/auth/verify", headers=uri)
        assert r.status_code == 401 and "authorization" not in r.headers
        async with _client(hq) as c:
            await c.post("/api/auth/login", json={"username": "tester", "password": PW})
            r = await c.get("/api/auth/verify", headers={**uri, "Origin": "https://evil.example"})
            assert r.status_code == 403 and "authorization" not in r.headers
        assert env["PASSWORD"] != env["AGENT_HQ_TOOL_TOKEN"]
        passwords.append(env["PASSWORD"])
    assert len(set(passwords)) == 2
    env = docker.containers["ahq-workbench-1"]["body"]["Env"]
    assert not any(e.startswith("PASSWORD=") for e in env)  # no viewer, no password
    for uri in ("/", "/desktops/workbench-1/", "/desktops/desktop-9/", "/desktops/desktop-1", "/x/desktops/desktop-1/"):
        r = await hq.http.get("/api/auth/verify", headers={"X-Forwarded-Uri": uri})
        assert r.status_code == 200 and "authorization" not in r.headers, uri


def test_caddy_passes_the_viewers_sign_in_on_and_keeps_your_session():
    text = (Path(__file__).resolve().parents[2] / "deploy" / "caddy" / "Caddyfile").read_text()
    ui, viewers = text.split("{$AHQ_SITE}:{$AHQ_VIEWER_PORT:8443} {")
    block = viewers[viewers.index("handle @desktop"):viewers.index("# Nothing else")]
    assert "copy_headers X-Ahq-User Authorization" in block
    assert f"{auth.COOKIE}=" in block and "header_up Cookie" in block
    # The chat page can show it in a frame; no other site can.
    assert 'header_down Content-Security-Policy "frame-ancestors https://{$AHQ_SITE}"' in block
    # Never served on the UI's own address, where a page from a desktop could act as you.
    assert ":3000" not in ui and "redir @desktop https://{$AHQ_SITE}:{$AHQ_VIEWER_PORT:8443}{uri}" in ui


def test_the_viewer_port_is_the_same_everywhere():
    import yaml

    caddy = yaml.safe_load((Path(__file__).resolve().parents[2] / "docker-compose.yml").read_text())["services"]["caddy"]
    assert "${AHQ_VIEWER_PORT:-8443}:${AHQ_VIEWER_PORT:-8443}" in caddy["ports"]
    assert caddy["environment"]["AHQ_VIEWER_PORT"] == "${AHQ_VIEWER_PORT:-8443}"


async def test_a_page_on_the_viewer_port_cant_act_as_you(hq):
    """It sends your cookie (cookies ignore ports), but it's another origin: writes and live
    updates are refused, and nothing lets it read a reply. Opening a viewer there is fine."""
    viewer = {"Origin": "https://hq.test:8443"}
    async with _client(hq) as c:
        await c.post("/api/auth/login", json={"username": "tester", "password": PW})
        at_ui = {**viewer, "X-Forwarded-Host": "hq.test"}
        assert (await c.post("/api/agents", json={}, headers=at_ui)).status_code == 403
        r = await c.get("/api/agents", headers=at_ui)
        assert "access-control-allow-origin" not in r.headers
        at_viewer = {**viewer, "X-Forwarded-Host": "hq.test:8443"}
        assert (await c.get("/api/auth/verify", headers=at_viewer)).status_code == 200


async def test_websocket_needs_sign_in(hq):
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    t = await hq.thread((await hq.agent(name="A", model="fake:worker"))["id"])
    with TestClient(hq.app) as tc:
        try:
            with tc.websocket_connect(f"/ws/threads/{t['id']}"):
                raise AssertionError("should be refused")
        except WebSocketDisconnect as e:
            assert e.code == 4401
        with tc.websocket_connect(f"/ws/threads/{t['id']}",
                                  headers={"Authorization": f"Bearer {hq.token}"}):
            pass


def test_cli_set_password(hq, capsys):
    assert auth._cli(["set-password", "tester", "--password", "a fresh password"]) == 0
    assert auth.check_password(auth.find_user("tester"), "a fresh password")
    assert auth._cli(["set-password", "nobody", "--password", "a fresh password"]) == 1
