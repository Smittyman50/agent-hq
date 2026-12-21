"""MQTT publisher: lets Agent HQ agents publish status and commands back to the lab, as an MCP server.

Tools:
  list_publish_topics()                      where this agent may publish, and the limits
  publish_status(name, state, detail, data)  a retained JSON status at <prefix>/<name>/status
  publish(topic, payload, qos, retain)       any topic on the allow-list (asks you first)

Agent HQ already listens on MQTT (Settings -> Events) and sends you notifications there.
This is the other direction: an agent reporting "backup check done, 2 warnings" for a
Home Assistant dashboard, or sending a command to something in the lab that listens on MQTT.

Listens on http://0.0.0.0:8810/mcp. Register that URL under Settings -> Tool servers (untick
"Prefix tool names", leave "Controls an agent desktop" unticked) and tick it on the agents
that should publish.

Settings (environment variables; all but the CA file and token can also be changed in Agent
HQ, under Settings -> System -> Tools, which wins until you reset it there):
  MQTT_PUBLISH_URL             broker, e.g. mqtt://agent-hq-pub:secret@broker:1883 (mqtts:// for TLS)
  MQTT_PUBLISH_CA_FILE         CA certificate for mqtts:// (e.g. your step-ca root); default: system CAs
  MQTT_PUBLISH_ALLOW           comma-separated topic filters `publish` may use (default agent-hq/agents/#)
  MQTT_PUBLISH_DENY            filters that are always refused, even if allowed
                               (default agent-hq/notifications/#)
  MQTT_PUBLISH_STATUS_PREFIX   where publish_status writes (default agent-hq/agents)
  MQTT_PUBLISH_MAX_BYTES       largest payload, in bytes (default 16384)
  MQTT_PUBLISH_RATE_PER_MINUTE most messages per minute across all agents (default 30)
  MQTT_PUBLISH_TOKEN           bearer token every request must carry; give the server the header
                               "Authorization: Bearer <token>" under Settings -> Tool servers

Safety: topics starting with `$` and topics with wildcards are refused; `publish` asks for
your approval by default ("agent_hq/approval": "ask"), `publish_status` doesn't. Change either
per tool under Settings -> Tool servers -> Approvals. Give the broker user write access only to the
topics you allow here, so the broker enforces the same limits.

Watch for loops: if an Events subscription in Agent HQ matches a topic agents publish to,
each publish wakes an agent again. Keep publish topics outside your subscription filters.
"""

from __future__ import annotations

import asyncio
import json
import hmac
import os
import re
import ssl
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any
from urllib.parse import unquote, urlparse

import aiomqtt
from fastmcp import FastMCP


def _filters(value: str) -> list[str]:
    return [f.strip() for f in value.split(",") if f.strip()]


CA_FILE = os.environ.get("MQTT_PUBLISH_CA_FILE", "")
TIMEOUT = 10.0

# Settings -> System -> Tools in Agent HQ: what you save there reaches this server as
# POST /agent-hq/config and wins over the environment, until you reset it there (then the
# environment's value is back). Agent HQ sends it again when this server restarts, within
# AHQ_TOOL_TOKEN_INTERVAL. Taken only when this server has a bearer token: without one,
# anything that can reach this container could widen its allow-list.
CONFIG_PATH = "/agent-hq/config"
CONFIG_KIND = "mqtt-publisher"
CONFIG_KEYS = ("MQTT_PUBLISH_URL", "MQTT_PUBLISH_ALLOW", "MQTT_PUBLISH_DENY", "MQTT_PUBLISH_STATUS_PREFIX",
               "MQTT_PUBLISH_MAX_BYTES", "MQTT_PUBLISH_RATE_PER_MINUTE")
NUMBERS = ("MQTT_PUBLISH_MAX_BYTES", "MQTT_PUBLISH_RATE_PER_MINUTE")
_live: dict[str, str] = {}
_config_open = False  # True once this server runs with a token (see __main__)


def setting(name: str, default: str = "") -> str:
    return _live[name] if name in _live else os.environ.get(name, default)


def _number(name: str, default: int) -> int:
    try:
        return int(setting(name, str(default)))
    except ValueError:
        return default


def broker_url() -> str:
    return setting("MQTT_PUBLISH_URL").strip()


def allowed() -> list[str]:
    return _filters(setting("MQTT_PUBLISH_ALLOW", "agent-hq/agents/#"))


def denied() -> list[str]:
    return _filters(setting("MQTT_PUBLISH_DENY", "agent-hq/notifications/#"))


def status_prefix() -> str:
    return setting("MQTT_PUBLISH_STATUS_PREFIX", "agent-hq/agents").strip().strip("/")


def max_bytes() -> int:
    return _number("MQTT_PUBLISH_MAX_BYTES", 16384)


def rate_per_minute() -> int:
    return max(1, _number("MQTT_PUBLISH_RATE_PER_MINUTE", 30))


def config_version(values: dict[str, str]) -> str:
    """What Agent HQ compares with what it would send: the same on both sides."""
    import hashlib
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]


def set_config(values) -> None:
    if not isinstance(values, dict) or any(k not in CONFIG_KEYS or not isinstance(v, str) for k, v in values.items()):
        raise ValueError(f"values must be text, for {', '.join(CONFIG_KEYS)}")
    for k in NUMBERS:
        if k in values:
            int(values[k])  # ValueError if it isn't a number
    _live.clear()
    _live.update(values)

ASK = {"agent_hq/approval": "ask"}
ALLOW_META = {"agent_hq/approval": "allow"}

mcp = FastMCP("mqtt-publisher", instructions=(
    "Publish to the home lab's MQTT broker. Use publish_status to report your own state "
    "(retained, so dashboards show the latest), and publish only for topics on the allow-list "
    "(call list_publish_topics to see it). Publish only what your task calls for; never "
    "publish secrets."))


class PublishError(Exception):
    pass


# --------------------------------------------------------------------------- topics

def topic_matches(topic_filter: str, topic: str) -> bool:
    """MQTT wildcard matching: + matches one level, # matches the rest."""
    f_parts, t_parts = topic_filter.split("/"), topic.split("/")
    for i, f in enumerate(f_parts):
        if f == "#":
            return True
        if i >= len(t_parts):
            return False
        if f != "+" and f != t_parts[i]:
            return False
    return len(f_parts) == len(t_parts)


def check_topic(topic: str, *, allow: list[str] | None) -> str:
    """Refuse malformed, system and denied topics; if `allow` is given, require a match."""
    topic = (topic or "").strip()
    if not topic:
        raise PublishError("topic is empty")
    if "+" in topic or "#" in topic:
        raise PublishError(f"{topic!r} has a wildcard; publish to one exact topic")
    if topic.startswith("$"):
        raise PublishError(f"{topic!r} is a broker system topic")
    if "\x00" in topic or len(topic.encode()) > 1024:
        raise PublishError("topic has a NUL character or is longer than 1024 bytes")
    for f in denied():
        if topic_matches(f, topic):
            raise PublishError(f"{topic!r} is reserved (MQTT_PUBLISH_DENY: {f})")
    if allow is not None and not any(topic_matches(f, topic) for f in allow):
        raise PublishError(f"{topic!r} is not on the allow-list ({', '.join(allow) or 'empty'}); "
                           "ask the user to allow it under Settings -> System -> Tools in Agent HQ (or MQTT_PUBLISH_ALLOW)")
    return topic


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9_-]+", "-", (name or "").strip().lower()).strip("-")
    if not s:
        raise PublishError("name is empty")
    return s[:64]


def encode(payload: Any) -> bytes:
    if payload is None:
        data = b""
    elif isinstance(payload, (bytes, bytearray)):
        data = bytes(payload)
    elif isinstance(payload, str):
        data = payload.encode()
    else:
        data = json.dumps(payload, default=str, separators=(",", ":")).encode()
    if len(data) > (limit := max_bytes()):
        raise PublishError(f"payload is {len(data)} bytes; the limit is {limit}")
    return data


# --------------------------------------------------------------------------- broker

_sent: deque[float] = deque()
_rate_lock = asyncio.Lock()


async def _take_slot() -> None:
    async with _rate_lock:
        now = time.monotonic()
        while _sent and now - _sent[0] > 60:
            _sent.popleft()
        if len(_sent) >= (rate := rate_per_minute()):
            wait = int(60 - (now - _sent[0])) + 1
            raise PublishError(f"rate limit reached ({rate}/minute); try again in {wait}s")
        _sent.append(now)


def client_args(url: str) -> dict:
    u = urlparse(url)
    if u.scheme not in ("mqtt", "mqtts", "tcp", "ssl"):
        raise PublishError(f"the broker address must be mqtt:// or mqtts://, not {u.scheme}://")
    tls = u.scheme in ("mqtts", "ssl")
    args: dict[str, Any] = {
        "hostname": u.hostname or "localhost", "port": u.port or (8883 if tls else 1883),
        # A fresh ID per connection, so concurrent publishes never kick each other off.
        "identifier": f"agent-hq-publisher-{uuid.uuid4().hex[:8]}"}
    if u.username:
        args["username"] = unquote(u.username)
        args["password"] = unquote(u.password or "")
    if tls:
        args["tls_context"] = ssl.create_default_context(cafile=CA_FILE or None)
    return args


async def send(topic: str, data: bytes, qos: int, retain: bool) -> None:
    url = broker_url()
    if not url:
        raise PublishError("no broker configured (the user sets it under Settings -> System -> Tools in Agent HQ, or MQTT_PUBLISH_URL)")
    if qos not in (0, 1, 2):
        raise PublishError("qos must be 0, 1 or 2")
    await _take_slot()
    try:
        async with asyncio.timeout(TIMEOUT):
            async with aiomqtt.Client(**client_args(url)) as client:
                await client.publish(topic, data, qos=qos, retain=retain)
    except TimeoutError as e:
        raise PublishError(f"the broker didn't answer within {TIMEOUT:.0f}s") from e
    except aiomqtt.MqttError as e:
        raise PublishError(f"broker refused or dropped the publish: {e}") from e


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- tools

@mcp.tool(meta=ALLOW_META, annotations={"readOnlyHint": True})
def list_publish_topics() -> dict:
    """Where you may publish: the allow-list for `publish`, reserved topics, your status topic
    pattern, and the size and rate limits."""
    return {"allowed": allowed(), "denied": denied(),
            "status_topic": f"{status_prefix()}/<name>/status",
            "max_payload_bytes": max_bytes(), "rate_per_minute": rate_per_minute(),
            "broker_configured": bool(broker_url())}


@mcp.tool(meta=ALLOW_META)
async def publish_status(name: str, state: str, detail: str = "", data: dict | None = None,
                         retain: bool = True) -> dict:
    """Report your state on MQTT, e.g. for a Home Assistant dashboard.

    Publishes JSON {"agent", "state", "detail", "data", "at"} to <prefix>/<name>/status, retained
    by default so subscribers see the latest state straight away. Use your own agent name as
    `name`; `state` is a short word such as ok, working, warning, error or idle; `detail` is one
    line for people; `data` holds any numbers worth graphing.
    """
    try:
        topic = check_topic(f"{status_prefix()}/{slug(name)}/status", allow=None)
        body = encode({"agent": name.strip(), "state": (state or "").strip()[:40],
                       "detail": (detail or "")[:500], "data": data or {}, "at": _now()})
        await send(topic, body, qos=1, retain=retain)
    except PublishError as e:
        return {"error": str(e)}
    return {"published": True, "topic": topic, "bytes": len(body), "retained": retain}


@mcp.tool(meta=ASK)
async def publish(topic: str, payload: str | dict | list | None = None, qos: int = 1,
                  retain: bool = False) -> dict:
    """Publish a message to one MQTT topic on the allow-list (see list_publish_topics).

    `payload` is sent as-is when it's text; objects and lists are sent as JSON. Use this for
    commands and messages other systems listen for. Set `retain` only for state that new
    subscribers should see (it stays on the broker until replaced). qos: 0, 1 (default) or 2.
    """
    try:
        topic = check_topic(topic, allow=allowed())
        body = encode(payload)
        await send(topic, body, qos=int(qos), retain=bool(retain))
    except PublishError as e:
        return {"error": str(e)}
    return {"published": True, "topic": topic, "bytes": len(body), "qos": int(qos), "retained": bool(retain)}


@mcp.custom_route(CONFIG_PATH, methods=["GET", "POST"])
async def agent_hq_config(request):
    """GET: which settings Agent HQ may send, and the version of what it sent last.
    POST {"values": {...}}: the settings saved in Agent HQ (all of them; one left out is reset)."""
    from starlette.responses import JSONResponse

    if request.method == "POST":
        if not _config_open:
            return JSONResponse({"error": "this server runs without a bearer token, so it takes no settings "
                                          "from outside"}, status_code=403)
        try:
            set_config((await request.json()).get("values"))
        except (ValueError, AttributeError) as e:
            return JSONResponse({"error": str(e) or "bad request"}, status_code=400)
    return JSONResponse({"kind": CONFIG_KIND, "keys": list(CONFIG_KEYS), "version": config_version(_live),
                         "accepts": _config_open})


_SENTRY_NAME = "mqtt-publisher"  # this server, in sentry reports
SENTRY_REPORT_DIR = os.environ.get("SENTRY_REPORT_DIR", "")  # e.g. /var/log/agent-hq-sentry


def report_to_sentry(kind: str, **detail) -> None:
    """Append one line for Agent HQ's sentry (docs/sentry.md, rule R1) to
    $SENTRY_REPORT_DIR/<server>.jsonl: a call refused for a missing or wrong token
    ("rejected"), or this server running with no token at all ("no_token"). Best effort:
    nothing is reported when the folder isn't set or can't be written."""
    if not SENTRY_REPORT_DIR:
        return
    import json as _json
    import time as _time
    name = os.environ.get("SENTRY_REPORT_NAME") or _SENTRY_NAME
    path = os.path.join(SENTRY_REPORT_DIR, f"{name}.jsonl")
    try:
        if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
            os.replace(path, path + ".1")  # keep it small; the sentry reads both
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps({"at": _time.time(), "server": name, "kind": kind, **detail}) + "\n")
    except OSError as e:
        print(f"warning: can't write the sentry report {path}: {e}", flush=True)


# Where Agent HQ puts this server's token when it looks after it (TOKEN_FROM_AGENT_HQ=1): hq
# writes the file into this container only, through the Docker API, so no other container
# can read it (docs/tools.md#tool-server-tokens).
TOKEN_FILE = os.environ.get("AGENT_HQ_TOKEN_FILE", "/tmp/agent-hq-token")
STATUS_PATH = "/agent-hq/token"


def _managed_by_agent_hq() -> bool:
    return os.environ.get("TOKEN_FROM_AGENT_HQ", "").lower() in ("1", "true", "yes", "on")


class BearerToken:
    """ASGI middleware: answer 401 to any HTTP request without "Authorization: Bearer <token>".
    Agent HQ sends the header (Settings -> Tool servers -> Headers), so only it can call these tools;
    anything else that can reach this container (a desktop, a workbench) can't use them to get
    around your approvals. Pure ASGI, so MCP's streamed responses pass through untouched.

    The token is either fixed (from the environment) or, with TOKEN_FROM_AGENT_HQ=1, the one
    Agent HQ writes to TOKEN_FILE; until that file exists every call is refused with 503.
    GET /agent-hq/token (no token needed) tells Agent HQ which it is, and whether the header it
    sent matches; it never shows the token."""

    def __init__(self, app, token: str = "", token_file: str | None = None) -> None:
        self.app = app
        self.fixed = f"Bearer {token}".encode() if token else b""
        self.token_file = token_file
        self._file_token = b""
        self._file_mtime = None

    def expected(self) -> bytes:
        if self.fixed:
            return self.fixed
        if not self.token_file:
            return b""
        try:
            mtime = os.stat(self.token_file).st_mtime_ns
        except OSError:
            self._file_token, self._file_mtime = b"", None
            return b""
        if mtime != self._file_mtime:
            try:
                with open(self.token_file, "rb") as f:
                    tok = f.read().strip()
            except OSError:
                tok = b""
            self._file_token = b"Bearer " + tok if tok else b""
            self._file_mtime = mtime
        return self._file_token

    async def _reply(self, send, status: int, body: bytes, ctype: bytes = b"text/plain", extra=()) -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", ctype), *extra]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        got = next((v for k, v in scope.get("headers") or () if k == b"authorization"), b"")
        want = self.expected()
        if scope.get("path") == STATUS_PATH and scope.get("method") == "GET":
            import json as _json
            source = "env" if self.fixed else ("file" if want else "none")
            body = {"source": source, "managed": bool(self.token_file) and not self.fixed,
                    "authorized": bool(want) and hmac.compare_digest(got, want)}
            return await self._reply(send, 200, _json.dumps(body).encode(), b"application/json")
        if not want:
            return await self._reply(send, 503, b"This tool server is waiting for its token from Agent HQ.\n")
        if not hmac.compare_digest(got, want):
            client = scope.get("client") or ("", 0)
            report_to_sentry("rejected", peer=client[0], method=scope.get("method", ""),
                             path=scope.get("path", ""), reason="wrong token" if got else "no token")
            return await self._reply(send, 401, b"This tool server needs its bearer token.\n",
                                     extra=[(b"www-authenticate", b"Bearer")])
        await self.app(scope, receive, send)


def token_middleware(token: str, managed: bool | None = None) -> list:
    """The middleware for mcp.run(): a fixed token from the environment, else the one Agent HQ
    looks after (TOKEN_FROM_AGENT_HQ=1), else no check at all (with a warning)."""
    from starlette.middleware import Middleware
    if token:
        return [Middleware(BearerToken, token=token)]
    if _managed_by_agent_hq() if managed is None else managed:
        print(f"token: waiting for Agent HQ to give this server its token ({TOKEN_FILE})", flush=True)
        return [Middleware(BearerToken, token_file=TOKEN_FILE)]
    print("warning: no bearer token set, so anything that can reach this server can call its tools", flush=True)
    report_to_sentry("no_token")
    return []


if __name__ == "__main__":
    middleware = token_middleware(os.environ.get("MQTT_PUBLISH_TOKEN", ""))
    _config_open = bool(middleware)
    mcp.run(transport="http", host="0.0.0.0", port=int(os.environ.get("MQTT_PUBLISH_PORT", "8810")),
            middleware=middleware)
