"""Tool server tokens looked after by Agent HQ (app/tool_tokens.py): hq gives each bundled
tool server's container its own token through the Docker API and sends it with every call,
so nothing needs an env file.

The tool servers are fake: each answers GET /agent-hq/token from the token the fake Docker
engine has put into its container, the way the real middleware reads its token file."""

from __future__ import annotations

import io
import json
import tarfile

import httpx
import pytest

from app import db, resources, tool_tokens
from app.models import ToolServer
from app.webhooks import unseal

from .test_resources import FakeDocker


class Lab(FakeDocker):
    """Docker with archives, plus the tool servers' status endpoints behind it."""

    def __init__(self) -> None:
        super().__init__(images=())
        self.files: dict[str, str] = {}      # container -> token written into it
        self.fixed: dict[str, str] = {}      # host -> token from its environment
        self.open: set[str] = set()          # hosts running without TOKEN_FROM_AGENT_HQ

    def handler(self, req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        if parts[0] == "containers" and len(parts) == 3 and parts[2] == "archive" and req.method == "PUT":
            assert req.url.params["path"] == "/tmp"
            with tarfile.open(fileobj=io.BytesIO(req.content)) as t:
                member = t.getmember("agent-hq-token")
                assert member.mode == 0o444
                self.files[parts[1]] = t.extractfile(member).read().decode().strip()
            self.calls.append(("PUT", req.url.path))
            return httpx.Response(200)
        return super().handler(req)

    def tool_server(self, req: httpx.Request) -> httpx.Response:
        host = req.url.host
        got = req.headers.get("authorization", "")
        if req.url.path != "/agent-hq/token":
            return httpx.Response(404)
        if host in self.open:
            return httpx.Response(200, json={"source": "none", "managed": False, "authorized": False})
        if host in self.fixed:
            return httpx.Response(200, json={"source": "env", "managed": False,
                                             "authorized": got == f"Bearer {self.fixed[host]}"})
        tokens = [self.files.get(c) for c in self.containers
                  if self.containers[c]["Labels"].get("com.docker.compose.service") == host]
        have = [t for t in tokens if t]
        return httpx.Response(200, json={"source": "file" if have else "none", "managed": True,
                                         "authorized": bool(have) and all(got == f"Bearer {t}" for t in tokens)})


@pytest.fixture
def lab(monkeypatch):
    fake = Lab()
    monkeypatch.setattr(resources, "docker",
                        lambda: resources.Docker(url="http://docker", transport=httpx.MockTransport(fake.handler)))
    return fake


async def _ensure(lab) -> dict[str, str]:
    return await tool_tokens.ensure(transport=httpx.MockTransport(lab.tool_server))


def _server(name: str) -> ToolServer:
    with db.session() as s:
        return next(t for t in s.exec(__import__("sqlmodel").select(ToolServer)).all() if t.name == name)


def _auth(name: str) -> str:
    return unseal(_server(name).headers["Authorization"])


async def _register(hq, name: str, url: str, **extra) -> dict:
    r = await hq.http.post("/api/tool-servers", json={"name": name, "transport": "http", "url": url, **extra})
    assert r.status_code == 201, r.text
    return r.json()


async def test_a_bundled_server_gets_its_own_token_with_nothing_to_edit(hq, lab):
    lab.add_compose("web-reader", [], networks=("agent-hq_tools",))
    lab.add_compose("mqtt-publisher", [], networks=("agent-hq_tools",))
    await _register(hq, "web", "http://web-reader:8800/mcp")
    await _register(hq, "mqtt", "http://mqtt-publisher:8810/mcp")
    out = await _ensure(lab)
    assert out == {"mqtt": "managed", "web": "managed"}
    web, mqtt = lab.files["agent-hq-web-reader-1"], lab.files["agent-hq-mqtt-publisher-1"]
    assert len(web) == 64 and web != mqtt                     # one each, nobody else's
    assert _auth("web") == f"Bearer {web}" and _auth("mqtt") == f"Bearer {mqtt}"
    state = (await hq.http.get("/api/tool-servers/tokens")).json()
    assert {v["status"] for v in state.values()} == {"managed"}
    # Already in place: nothing is written again.
    puts = len([c for c in lab.calls if c[0] == "PUT"])
    await _ensure(lab)
    assert len([c for c in lab.calls if c[0] == "PUT"]) == puts


async def test_a_recreated_container_gets_the_same_token_back(hq, lab):
    lab.add_compose("web-reader", [])
    await _register(hq, "web", "http://web-reader:8800/mcp")
    await _ensure(lab)
    token = lab.files.pop("agent-hq-web-reader-1")          # recreated: its file is gone
    assert (await _ensure(lab)) == {"web": "managed"}
    assert lab.files["agent-hq-web-reader-1"] == token and _auth("web") == f"Bearer {token}"


async def test_a_token_you_already_set_is_kept(hq, lab):
    lab.add_compose("lab-ops", [])
    await _register(hq, "ops", "http://lab-ops:8820/mcp", headers={"Authorization": "Bearer mine-0123456789"})
    await _ensure(lab)
    assert lab.files["agent-hq-lab-ops-1"] == "mine-0123456789"


async def test_tokens_from_the_environment_and_other_servers_are_left_alone(hq, lab):
    lab.add_compose("web-reader", [])
    lab.fixed["web-reader"] = "from-env"
    lab.open.add("gitea-mcp")
    await _register(hq, "web", "http://web-reader:8800/mcp")
    await _register(hq, "gitea", "http://gitea-mcp:8080/mcp")
    await _register(hq, "outside", "https://mcp.example.com/mcp")
    out = await _ensure(lab)
    assert out == {"gitea": "open", "outside": "skipped", "web": "yours"}
    assert lab.files == {} and "Authorization" not in _server("web").headers
    state = tool_tokens.get_state()
    assert state[_server("web").id]["status"] == "mismatch"   # yours, but the header is missing


async def test_without_docker_access_it_says_so(hq, lab, monkeypatch):
    monkeypatch.setattr(resources, "docker", lambda: resources.Docker(url=""))
    await _register(hq, "web", "http://web-reader:8800/mcp")
    assert (await tool_tokens.ensure(transport=httpx.MockTransport(lab.tool_server))) == {"web": "error"}
    assert "Docker access" in tool_tokens.get_state()[_server("web").id]["message"]
