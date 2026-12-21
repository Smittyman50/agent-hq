"""Settings -> System -> Tools, and the MQTT and chat settings that moved there from .env: the
bundled tool servers get what's saved in Agent HQ (app/tool_tokens.py sends it), a broker address
keeps its password masked and encrypted, and the MQTT bridge follows the address in effect.

The tool servers here are the real ones, run as processes, as in test_webreader.py and
test_mqtt_publisher.py."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from app import db, live_settings, tool_tokens
from app.config import settings
from app.models import SystemSetting, ToolServer
from app.webhooks import SEALED, seal

pytest.importorskip("fastmcp")
pytest.importorskip("trafilatura")
pytest.importorskip("feedparser")
from fastmcp import Client  # noqa: E402
from fastmcp.client.transports import StreamableHttpTransport  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
URL = "/api/system/settings"
TOKEN = "a-token-for-the-tests"


@pytest.fixture(autouse=True)
def put_back():
    yield
    live_settings.apply({})


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(script: str, port_var: str, env: dict) -> tuple[subprocess.Popen, int]:
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(ROOT / script)], env={**os.environ, port_var: str(port), **env},
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.time() + 30
    while time.time() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return proc, port
        time.sleep(0.2)
    proc.kill()
    raise RuntimeError(f"{script} did not start")


@pytest.fixture
def reader():
    proc, port = _start("webreader/webreader_mcp.py", "WEBREADER_PORT", {"WEBREADER_TOKEN": TOKEN})
    yield port
    proc.terminate()
    proc.wait(10)


@pytest.fixture
def publisher():
    proc, port = _start("mqttpublisher/mqtt_publisher_mcp.py", "MQTT_PUBLISH_PORT",
                        {"MQTT_PUBLISH_TOKEN": TOKEN, "MQTT_PUBLISH_ALLOW": "agent-hq/agents/#"})
    yield port
    proc.terminate()
    proc.wait(10)


def _register(name: str, port: int, token: str | None = TOKEN) -> ToolServer:
    # localhost, not 127.0.0.1: hq only talks to servers on its own networks (names without dots).
    with db.session() as s:
        srv = ToolServer(name=name, url=f"http://localhost:{port}/mcp",
                         headers={"Authorization": seal(f"Bearer {token}")} if token else {})
        s.add(srv)
        s.commit()
        s.refresh(srv)
        return srv


async def _send(srv: ToolServer) -> str:
    async with httpx.AsyncClient(timeout=10) as client:
        return await tool_tokens.send_config(srv, client)


async def _tools(port: int) -> set[str]:
    t = StreamableHttpTransport(f"http://127.0.0.1:{port}/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
    async with Client(t) as c:
        return {x.name for x in await c.list_tools()}


async def _call(port: int, tool: str, **args):
    t = StreamableHttpTransport(f"http://127.0.0.1:{port}/mcp", headers={"Authorization": f"Bearer {TOKEN}"})
    async with Client(t) as c:
        res = await c.call_tool(tool, args)
        return res.structured_content if res.structured_content is not None else json.loads(res.content[0].text)


async def _group(hq, title: str) -> dict:
    return next(g for t in (await hq.http.get(URL)).json() for g in t["groups"] if g["title"] == title)


async def _item(hq, key: str) -> dict:
    return next(i for t in (await hq.http.get(URL)).json() for g in t["groups"] for i in g["items"] if i["key"] == key)


async def test_the_web_reader_gets_what_is_saved_and_a_reset_gives_back_its_own(hq, reader):
    srv = _register("web-reader", reader)
    assert "aren't in use" in (await _group(hq, "Web reader"))["hint"]
    assert await _send(srv) == "current"  # nothing saved: nothing to send
    assert await _tools(reader) == {"read_feed", "fetch_page"}  # no SearXNG, no search

    r = await hq.http.put(URL, json={"searxng_url": "http://searxng:8888/", "webreader_allow_hosts": "Wiki.Example.com, nas",
                                     "webreader_max_chars": 3000})
    assert r.status_code == 200, r.text
    assert tool_tokens.config_version({"SEARXNG_URL": "http://searxng:8888", "WEBREADER_ALLOW_HOSTS": "wiki.example.com,nas",
                                       "WEBREADER_MAX_CHARS": "3000"}) == tool_tokens.config_version(
        live_settings.tool_values("web-reader"))
    assert await _send(srv) == "current"
    assert await _tools(reader) == {"read_feed", "fetch_page", "search_web"}
    assert "Changes reach web-reader" in (await _group(hq, "Web reader"))["hint"]
    async with httpx.AsyncClient() as c:  # what it holds now
        held = (await c.get(f"http://127.0.0.1:{reader}/agent-hq/config", headers={"Authorization": f"Bearer {TOKEN}"})).json()
    assert held["version"] == tool_tokens.config_version(live_settings.tool_values("web-reader"))

    await hq.http.put(URL, json={"searxng_url": None})
    assert await _send(srv) == "current"
    assert await _tools(reader) == {"read_feed", "fetch_page"}


async def test_a_server_running_without_a_token_takes_no_settings(hq):
    proc, port = _start("webreader/webreader_mcp.py", "WEBREADER_PORT", {})
    try:
        srv = _register("open-reader", port, token=None)
        await hq.http.put(URL, json={"searxng_url": "http://searxng:8888"})
        assert await _send(srv) == "error"
        assert "runs without a bearer token" in (await _group(hq, "Web reader"))["hint"]
        async with httpx.AsyncClient() as c:  # nor from anything else that can reach it
            r = await c.post(f"http://127.0.0.1:{port}/agent-hq/config", json={"values": {"WEBREADER_ALLOW_HOSTS": "nas"}})
        assert r.status_code == 403
    finally:
        proc.terminate()
        proc.wait(10)


async def test_only_with_its_token(hq, reader):
    async with httpx.AsyncClient() as c:
        r = await c.post(f"http://127.0.0.1:{reader}/agent-hq/config", json={"values": {"WEBREADER_ALLOW_HOSTS": "nas"}})
        assert r.status_code == 401
        r = await c.post(f"http://127.0.0.1:{reader}/agent-hq/config", headers={"Authorization": f"Bearer {TOKEN}"},
                         json={"values": {"PATH": "/tmp"}})
        assert r.status_code == 400


async def test_the_publisher_gets_its_broker_with_the_password_kept_secret(hq, publisher, monkeypatch):
    monkeypatch.setattr(settings, "secret_key", "a long passphrase for tests")
    srv = _register("mqtt-publisher", publisher)
    r = await hq.http.put(URL, json={"mqtt_publish_url": "mqtt://pub:s3cret@broker:1883",
                                     "mqtt_publish_allow": "agent-hq/agents/#, homelab/cmd/+/power",
                                     "mqtt_publish_max_bytes": 2, "mqtt_publish_rate_per_minute": 12})
    assert r.status_code == 200, r.text
    with db.session() as s:
        stored = s.get(SystemSetting, live_settings.KEY).value["mqtt_publish_url"]
    assert stored.startswith(SEALED) and "s3cret" not in stored
    shown = await _item(hq, "mqtt_publish_url")
    assert shown["value"] == f"mqtt://pub:{live_settings.MASK}@broker:1883" and "dots" in shown["help"]
    assert "s3cret" not in (await hq.http.get(URL)).text

    # Saved again with the dots: a new host, the same password.
    await hq.http.put(URL, json={"mqtt_publish_url": f"mqtt://pub:{live_settings.MASK}@broker2:1883"})
    assert settings.mqtt_publish_url == "mqtt://pub:s3cret@broker2:1883"

    assert await _send(srv) == "current"
    got = await _call(publisher, "list_publish_topics")
    assert got["allowed"] == ["agent-hq/agents/#", "homelab/cmd/+/power"] and got["broker_configured"]
    assert (got["max_payload_bytes"], got["rate_per_minute"]) == (2048, 12)


async def test_a_masked_address_with_nothing_to_keep_is_refused(hq):
    r = await hq.http.put(URL, json={"mqtt_url": f"mqtt://hq:{live_settings.MASK}@broker:1883"})
    assert r.status_code == 422 and "type the password in full" in r.json()["detail"]


@pytest.mark.parametrize("body,why", [
    ({"mqtt_url": "http://broker:1883"}, "mqtt://user:password@broker"),
    ({"mqtt_publish_url": "broker"}, "mqtt://user:password@broker"),
    ({"mqtt_notify_topic": "agent-hq/#"}, "one topic without wildcards"),
    ({"mqtt_publish_allow": "agent-hq/#/x"}, "isn't a topic filter"),
    ({"mqtt_publish_deny": "home+/x"}, "isn't a topic filter"),
    ({"webreader_allow_hosts": "wiki, http://nas"}, "isn't a host name"),
    ({"telegram_api_url": ""}, "can't be empty"),
    ({"discord_api_url": "discord.com"}, "use a whole address"),
    ({"webreader_max_chars": 10}, "from 1000 to 200000"),
])
async def test_wrong_values_are_refused(hq, body, why):
    r = await hq.http.put(URL, json=body)
    assert r.status_code == 422 and why in r.json()["detail"], r.text


async def test_chat_channel_addresses_and_the_notifications_topic(hq):
    await hq.http.put(URL, json={"telegram_api_url": "http://bot-api:8081/", "mqtt_notify_topic": "/lab/hq/"})
    assert (settings.telegram_api_url, settings.mqtt_notify_topic) == ("http://bot-api:8081", "lab/hq")
    await hq.http.put(URL, json={"telegram_api_url": None})
    assert settings.telegram_api_url == "https://api.telegram.org"


async def test_the_mqtt_bridge_follows_the_broker_address(hq):
    from amqtt.broker import Broker as MqttBroker

    from app.mqtt_bridge import MqttBridge

    port = _free_port()
    broker = MqttBroker({"listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{port}"}},
                         "plugins": {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}}})
    await broker.start()
    bridge = MqttBridge(hq.runtime, refresh_seconds=0.2, check_seconds=0.05)
    task = asyncio.create_task(bridge.run())
    try:
        assert not bridge.enabled
        await asyncio.sleep(0.2)
        assert not bridge.connected.is_set()
        await hq.http.put(URL, json={"mqtt_url": f"mqtt://127.0.0.1:{port}"})
        await asyncio.wait_for(bridge.connected.wait(), 10)
        status = (await hq.http.get("/api/system/status")).json()
        assert "mqtt" in status
        await hq.http.put(URL, json={"mqtt_url": None})  # back to .env's: none
        for _ in range(100):
            if not bridge.connected.is_set():
                break
            await asyncio.sleep(0.05)
        assert not bridge.connected.is_set() and not bridge.enabled
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await broker.shutdown()
