"""Tool server tokens, looked after by Agent HQ (docs/tools.md#tool-server-tokens).

The bundled tool servers (web reader, MQTT publisher, lab tools) refuse calls without their
bearer token. Run with TOKEN_FROM_AGENT_HQ=1 (as docker-compose.yml and the lab example do),
they get that token from Agent HQ instead of from an env file, so nothing needs editing:

* Every AHQ_TOOL_TOKEN_INTERVAL seconds (and right after you add or change a tool server),
  hq asks each HTTP tool server `GET /agent-hq/token`, which says whether its token is fixed
  (from its environment: left to you), looked after by Agent HQ, or still missing, and
  whether the header hq sends matches.
* For one Agent HQ looks after, hq makes a token (or keeps the one already in the server's
  Authorization header), writes it into that server's container only, at
  /tmp/agent-hq-token, through the Docker API (docker-proxy), and sets the header. No other
  container can read it: not the other tool servers, not the agents' desktops or workbenches.
* A recreated container has lost its token and refuses calls (503) until hq gives it back,
  within one interval. Several containers of one service each get it.

What happened is kept per server and shown under Settings -> Tool servers.

The same look sends the bundled servers their settings from Settings -> System -> Tools
(app/live_settings.py). A server that takes them says so at `GET /agent-hq/config`, with which
kind it is, which settings it takes, and the version of what it holds. When that isn't the
version of what's saved here (you changed something, or the container was recreated), hq posts
them all: only the ones saved here, so a setting you reset goes back to the server's own
environment. Behind the server's token, and refused by a server without one.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import secrets
import tarfile
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from sqlmodel import select

from . import db, resources
from .config import settings
from .models import SystemSetting, ToolServer, Transport

log = logging.getLogger("agent_hq.tool_tokens")

STATE_KEY = "tool_tokens"
CONFIG_STATE_KEY = "tool_config"
STATUS_PATH = "/agent-hq/token"
CONFIG_PATH = "/agent-hq/config"
TOKEN_DIR, TOKEN_NAME = "/tmp", "agent-hq-token"


def get_state() -> dict[str, Any]:
    with db.session() as s:
        row = s.get(SystemSetting, STATE_KEY)
        return dict(row.value) if row else {}


def get_config_state() -> dict[str, Any]:
    with db.session() as s:
        row = s.get(SystemSetting, CONFIG_STATE_KEY)
        return dict(row.value) if row else {}


def _set_state(server_id: str, key: str = STATE_KEY, **values: Any) -> None:
    with db.session() as s:
        row = s.get(SystemSetting, key) or SystemSetting(key=key, value={})
        state = dict(row.value or {})
        state[server_id] = {**values, "at": time.time()}
        row.value = state
        s.add(row)
        s.commit()


def _bearer(srv: ToolServer) -> tuple[str | None, str]:
    """The header's name as stored, and the token in it ('' when there's none)."""
    from .webhooks import unseal

    for k, v in (srv.headers or {}).items():
        if k.lower() == "authorization":
            val = unseal(v)
            return k, val[7:].strip() if val.lower().startswith("bearer ") else ""
    return None, ""


def _tar(token: str) -> bytes:
    buf = io.BytesIO()
    data = (token + "\n").encode()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo(TOKEN_NAME)
        info.size, info.mode, info.mtime = len(data), 0o444, int(time.time())
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


async def _status(client: httpx.AsyncClient, base: str, token: str) -> dict[str, Any] | None:
    try:
        r = await client.get(base + STATUS_PATH, headers={"Authorization": f"Bearer {token}"} if token else {})
    except httpx.HTTPError:
        return None
    if r.status_code != 200 or not r.headers.get("content-type", "").startswith("application/json"):
        return None
    try:
        body = r.json()
    except ValueError:
        return None
    return body if isinstance(body, dict) and "source" in body else None


async def _containers(d: resources.Docker, host: str) -> list[str]:
    """The containers behind a tool server's host name: the compose service of that name, or
    a container of that name."""
    found = await d.compose_containers(host)
    if found:
        return [(c.get("Names") or [c.get("Id")])[0].lstrip("/") for c in found]
    info = await d.inspect(host)
    return [host] if info else []


async def ensure_one(srv: ToolServer, d: resources.Docker, client: httpx.AsyncClient) -> str:
    """Look after one server's token. Returns what's now true of it (also saved)."""
    u = urlparse(srv.url or "")
    # Only servers on Agent HQ's own networks (a container name, no dots): never ask a
    # server out on your LAN or the internet about tokens.
    if u.scheme not in ("http", "https") or not u.hostname or "." in u.hostname:
        return "skipped"
    base = f"{u.scheme}://{u.netloc}"
    header, token = _bearer(srv)
    st = await _status(client, base, token)
    if st is None:
        _set_state(srv.id, status="unsupported")
        return "unsupported"
    if st.get("source") == "env":
        _set_state(srv.id, status="yours" if st.get("authorized") else "mismatch",
                   message="" if st.get("authorized") else
                   "Its token is set in its environment and the Authorization header here doesn't match it.")
        return "yours"
    if not st.get("managed"):
        _set_state(srv.id, status="open", message="It runs without a token. Restart it with "
                   "TOKEN_FROM_AGENT_HQ=1 (as docker-compose.yml does) and Agent HQ gives it one.")
        return "open"
    if st.get("authorized"):
        _set_state(srv.id, status="managed")
        return "managed"
    if not d.enabled:
        _set_state(srv.id, status="error", message="Agent HQ needs Docker access (docker-proxy) to give it its token.")
        return "error"
    token = token or secrets.token_hex(32)
    try:
        names = await _containers(d, u.hostname)
        if not names:
            _set_state(srv.id, status="error", message=f"Can't find the container for {u.hostname}.")
            return "error"
        for name in names:
            await d.put_archive(name, TOKEN_DIR, _tar(token))
    except resources.DockerError as e:
        _set_state(srv.id, status="error", message=str(e))
        return "error"
    from .webhooks import seal

    with db.session() as s:
        row = s.get(ToolServer, srv.id)
        if row is not None:
            headers = {k: v for k, v in (row.headers or {}).items() if k.lower() != "authorization"}
            headers[header or "Authorization"] = seal(f"Bearer {token}")
            row.headers = headers
            s.add(row)
            s.commit()
    after = await _status(client, base, token)
    ok = bool(after and after.get("authorized"))
    _set_state(srv.id, status="managed" if ok else "error", containers=names,
               message="" if ok else "It didn't accept the token Agent HQ gave it.")
    if ok:
        log.info("gave the tool server %s its token (%s)", srv.name, ", ".join(names))
    return "managed" if ok else "error"


def config_version(values: dict[str, str]) -> str:
    """The same as the tool servers' own config_version()."""
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


async def send_config(srv: ToolServer, client: httpx.AsyncClient) -> str:
    """Give one server the settings saved for it, if it takes any. Returns what happened."""
    from . import live_settings

    u = urlparse(srv.url or "")
    if u.scheme not in ("http", "https") or not u.hostname or "." in u.hostname:
        return "skipped"  # only servers on Agent HQ's own networks, as for tokens
    base = f"{u.scheme}://{u.netloc}"
    with db.session() as s:  # the header may have just been set
        srv = s.get(ToolServer, srv.id) or srv
    _, token = _bearer(srv)
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        r = await client.get(base + CONFIG_PATH, headers=auth)
        body = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        body = None
    kind = body.get("kind") if isinstance(body, dict) else None
    if kind not in live_settings.TOOL_SETTINGS:
        return "unsupported"  # not one of the bundled servers, or it can't be asked yet
    keys = set(body.get("keys") or ())
    wanted = {k: v for k, v in live_settings.tool_values(kind).items() if k in keys}

    def note(status: str, message: str = "") -> str:
        _set_state(srv.id, CONFIG_STATE_KEY, kind=kind, name=srv.name, status=status, message=message)
        return status

    if body.get("version") == config_version(wanted):
        return note("current")
    if not body.get("accepts"):
        return note("error", "it runs without a bearer token, so it takes no settings from Agent HQ. Run it with "
                             "TOKEN_FROM_AGENT_HQ=1, as docker-compose.yml does.")
    try:
        r = await client.post(base + CONFIG_PATH, headers=auth, json={"values": wanted})
        after = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except (httpx.HTTPError, ValueError) as e:
        return note("error", f"couldn't send it the settings: {e}")
    if r.status_code != 200 or after.get("version") != config_version(wanted):
        return note("error", f"it didn't take the settings: {after.get('error') or f'HTTP {r.status_code}'}")
    log.info("sent the tool server %s its settings (%s)", srv.name, ", ".join(sorted(wanted)) or "none: its own")
    return note("current")


_lock = asyncio.Lock()


async def ensure(d: resources.Docker | None = None, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, str]:
    """One look at every HTTP tool server Agent HQ doesn't run as a resource. Servers of an
    adopted resource still count: compose runs its container (a lab tools instance from
    deploy/lab/compose.example.yml, say), so its token is still Agent HQ's to give."""
    from .models import Resource

    async with _lock:  # one look at a time; a second caller waits for its turn
        d = d or resources.docker()
        with db.session() as s:
            managed = {r.id for r in s.exec(select(Resource).where(Resource.managed == True)).all()}  # noqa: E712
            servers = [t for t in s.exec(select(ToolServer).where(ToolServer.transport == Transport.http)).all()
                       if not t.resource_id or t.resource_id not in managed]
        out: dict[str, str] = {}
        async with httpx.AsyncClient(timeout=5, transport=transport) as client:
            for srv in servers:
                if not srv.enabled:
                    continue
                try:
                    out[srv.name] = await ensure_one(srv, d, client)
                except Exception as e:  # one server's trouble doesn't stop the others
                    log.warning("tool server token for %s: %s", srv.name, e)
                    out[srv.name] = "error"
                try:
                    await send_config(srv, client)
                except Exception as e:
                    log.warning("tool server settings for %s: %s", srv.name, e)
        return out


_wake: asyncio.Event | None = None


def wake() -> None:
    if _wake is not None:
        _wake.set()


async def loop() -> None:
    global _wake
    _wake = asyncio.Event()
    await asyncio.sleep(3)
    while True:
        try:
            await ensure()
        except Exception as e:  # never let this loop die
            log.warning("tool server tokens: %s", e)
        try:
            await asyncio.wait_for(_wake.wait(), max(5.0, settings.tool_token_interval))
        except asyncio.TimeoutError:
            pass
        _wake.clear()
