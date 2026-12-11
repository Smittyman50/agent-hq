"""Lab tools instances run from the UI (app/lab.py): resources of kind "lab"."""

from __future__ import annotations

import io
import json
import sys
import tarfile
from pathlib import Path

import httpx
import pytest
from sqlmodel import select

from app import db, lab, resources
from app import webhooks as wh
from app.config import settings
from app.models import Resource, SystemSetting, ToolServer

from .test_resources import FakeDocker

ROOT = Path(__file__).resolve().parents[2]
LABIMG = "agent-hq/labtools:latest"

INVENTORY = """\
proxmox:
  url: https://pve1.home.arpa:8006
ssh_hosts:
  - name: dhcp
    host: dhcp.home.arpa
    services: [isc-kea-dhcp4-server]
  - name: dns
    host: dns.home.arpa
    port: 2222
    services: [dns]
"""


class LabDocker(FakeDocker):
    """FakeDocker plus what lab tools need: files out of a container, waiting for one, its
    output, and compose containers with an environment."""

    def __init__(self) -> None:
        super().__init__(images=("agent-hq/desktop:latest", "agent-hq/workbench:latest", LABIMG))
        self.files: dict[tuple[str, str], str] = {}
        self.output = ""

    def add_lab_compose(self, service: str, env: dict[str, str]) -> str:
        name = self.add_compose(service, [], networks=("agent-hq_tools", "agent-hq_tools-out"))
        self.containers[name]["Config"]["Env"] = [f"{k}={v}" for k, v in env.items()]
        return name

    def handler(self, req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        if parts[0] == "containers" and len(parts) == 3 and parts[1] in self.containers:
            if parts[2] == "archive" and req.method == "GET":
                text = self.files.get((parts[1], req.url.params["path"]))
                if text is None:
                    return httpx.Response(404, json={"message": "no such file"})
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w") as t:
                    data = text.encode()
                    info = tarfile.TarInfo(req.url.params["path"].rsplit("/", 1)[-1])
                    info.size = len(data)
                    t.addfile(info, io.BytesIO(data))
                return httpx.Response(200, content=buf.getvalue())
            if parts[2] == "wait":
                self.calls.append(("POST", req.url.path))
                return httpx.Response(200, json={"StatusCode": 0})
            if parts[2] == "logs":
                self.calls.append(("GET", req.url.path))
                return httpx.Response(200, content=self.output.encode())
        return super().handler(req)


@pytest.fixture
def docker(monkeypatch):
    fake = LabDocker()
    monkeypatch.setattr(resources, "docker",
                        lambda: resources.Docker(url="http://docker", transport=httpx.MockTransport(fake.handler)))
    return fake


@pytest.fixture
def sealed(monkeypatch):
    monkeypatch.setattr(settings, "secret_key", "a long passphrase for tests")


def env_of(docker: LabDocker, name: str) -> dict[str, str]:
    return dict(x.split("=", 1) for x in docker.containers[name]["body"]["Env"])


def _server(name: str) -> ToolServer:
    with db.session() as s:
        return s.exec(select(ToolServer).where(ToolServer.name == name)).one()


# --------------------------------------------------------------------------- in step with labtools


def test_integrations_and_credentials_match_labtools():
    sys.path.insert(0, str(ROOT / "labtools"))
    from labtools.integrations import INTEGRATIONS

    assert list(lab.INTEGRATIONS) == list(INTEGRATIONS)
    source = "\n".join(p.read_text() for p in (ROOT / "labtools" / "labtools").glob("*.py"))
    for name in lab.field_names(list(lab.INTEGRATIONS)):
        assert f'"{name}"' in source, f"labtools never reads {name}"
    example = (ROOT / "deploy" / "lab" / "compose.example.yml").read_text()
    for x in lab.STARTERS:
        assert f"LABTOOLS_NAME: {x['name']}" in example


def test_example_inventory_is_valid():
    data, warnings = lab.check_inventory(lab.example_inventory())
    assert "mikrotik" in data and not warnings


# --------------------------------------------------------------------------- instances


async def test_instance_is_created_locked_down_with_its_own_token_and_credentials(hq, docker, sealed):
    a = await hq.agent(name="Mainframe", description="Watches systems")
    r = await hq.http.post("/api/lab/instances", json={
        "name": "lab-systems", "integrations": ["truenas", "proxmox"], "access": "read",
        "env": {"PROXMOX_TOKEN": "mon@pve!ro=s3cret", "TRUENAS_API_KEY": "k-1"}, "agent_ids": [a["id"]]})
    assert r.status_code == 201, r.text
    res = r.json()
    assert res["kind"] == "lab" and res["status"] == "running" and res["scope"] == "shared"
    assert res["lab"]["integrations"] == ["proxmox", "truenas"]  # the usual order
    assert res["lab"]["env"]["PROXMOX_TOKEN"].startswith(wh.SEALED)
    assert "token" not in res["lab"] and "s3cret" not in json.dumps(res)
    assert [x["name"] for x in res["agents"]] == ["Mainframe"]

    c = docker.containers["ahq-lab-systems"]
    body = c["body"]
    env = env_of(docker, "ahq-lab-systems")
    assert env["LABTOOLS_INTEGRATIONS"] == "proxmox,truenas" and env["LABTOOLS_ACCESS"] == "read"
    assert env["PROXMOX_TOKEN"] == "mon@pve!ro=s3cret" and env["TRUENAS_API_KEY"] == "k-1"
    assert "LAB_INVENTORY_YAML" not in env and "LABTOOLS_SSH_KEY_DATA" not in env
    hc = body["HostConfig"]
    assert hc["ReadonlyRootfs"] and hc["CapDrop"] == ["ALL"] and hc["NetworkMode"] == "agent-hq_tools"
    assert body["NetworkingConfig"]["EndpointsConfig"]["agent-hq_tools"]["Aliases"] == ["lab-systems"]
    assert "agent-hq_tools-out" in c["NetworkSettings"]["Networks"]
    assert "agent-hq_default" not in c["NetworkSettings"]["Networks"]

    srv = _server("lab-systems")
    assert srv.url == "http://lab-systems:8820/mcp" and srv.read_only and not srv.prefix_tools
    assert wh.unseal(srv.headers["Authorization"]) == f"Bearer {env['LABTOOLS_TOKEN']}"
    assert len(env["LABTOOLS_TOKEN"]) > 30


async def test_names_and_integrations_are_checked(hq, docker):
    bad = await hq.http.post("/api/lab/instances", json={"name": "Lab Net", "integrations": ["dns"]})
    assert bad.status_code == 422
    bad = await hq.http.post("/api/lab/instances", json={"name": "workbench-9", "integrations": ["dns"]})
    assert bad.status_code == 422
    bad = await hq.http.post("/api/lab/instances", json={"name": "lab-x", "integrations": ["telnet"]})
    assert bad.status_code == 422
    bad = await hq.http.post("/api/lab/instances", json={"name": "lab-x", "integrations": ["dns"],
                                                         "env": {"PROXMOX_TOKEN": "x"}})
    assert bad.status_code == 422  # not a setting of dns
    ok = await hq.http.post("/api/lab/instances", json={"name": "lab-x", "integrations": ["dns"]})
    assert ok.status_code == 201
    again = await hq.http.post("/api/lab/instances", json={"name": "lab-x", "integrations": ["probes"]})
    assert again.status_code == 409


async def test_changes_recreate_and_drop_credentials_of_removed_integrations(hq, docker, sealed):
    res = (await hq.http.post("/api/lab/instances", json={
        "name": "lab-net", "integrations": ["dns", "dhcp"], "env": {"TECHNITIUM_TOKEN": "t", "KEA_USER": "kea",
                                                                    "KEA_PASSWORD": "p"}})).json()
    kept = res["lab"]["env"]["TECHNITIUM_TOKEN"]
    assert res["lab"]["env"]["KEA_USER"] == "kea"  # user names aren't secret
    first = docker.containers["ahq-lab-net"]["Id"]
    docker.calls.clear()
    r = await hq.http.put(f"/api/lab/instances/{res['id']}", json={
        "integrations": ["dns", "probes"], "access": "write", "env": {"TECHNITIUM_TOKEN": kept}})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["lab"] == {"integrations": ["dns", "probes"], "access": "write", "env": {"TECHNITIUM_TOKEN": kept}}
    assert ("DELETE", f"/containers/{first}") in docker.calls  # recreated
    env = env_of(docker, "ahq-lab-net")
    assert env["TECHNITIUM_TOKEN"] == "t" and "KEA_PASSWORD" not in env and env["LABTOOLS_ACCESS"] == "write"
    assert not _server("lab-net").read_only

    docker.calls.clear()
    same = await hq.http.put(f"/api/lab/instances/{res['id']}", json={"access": "write"})
    assert same.status_code == 200 and not any(m == "DELETE" for m, _ in docker.calls)


async def test_starter_set(hq, docker):
    r = await hq.http.post("/api/lab/starter")
    assert r.status_code == 200, r.text
    made = {x["name"]: x for x in r.json()}
    assert set(made) == {"lab-network", "lab-systems", "lab-monitoring", "lab-ops"}
    assert made["lab-ops"]["lab"]["access"] == "write" and made["lab-ops"]["lab"]["integrations"] == list(lab.INTEGRATIONS)
    assert all(x["lab"]["access"] == "read" for n, x in made.items() if n != "lab-ops")
    assert (await hq.http.post("/api/lab/starter")).status_code == 409
    assert all(x["taken"] for x in (await hq.http.get("/api/lab")).json()["starters"])


# --------------------------------------------------------------------------- lab setup


async def test_setup_is_checked_saved_and_reaches_every_instance(hq, docker):
    await hq.http.post("/api/lab/instances", json={"name": "lab-a", "integrations": ["proxmox"]})
    assert (await hq.http.put("/api/lab/setup", json={"inventory": "proxmox: [oops"})).status_code == 422
    assert (await hq.http.put("/api/lab/setup", json={"inventory": "ssh_hosts:\n  - name: x\n"})).status_code == 422
    assert (await hq.http.put("/api/lab/setup", json={"ca_pem": "not a cert"})).status_code == 422
    r = await hq.http.put("/api/lab/setup", json={"inventory": INVENTORY + "extra: 1\n"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["recreated"] == ["lab-a"] and any("extra" in w for w in body["warnings"])
    assert body["setup"]["ssh_hosts"] == ["dhcp.home.arpa", "dns.home.arpa:2222"]
    assert env_of(docker, "ahq-lab-a")["LAB_INVENTORY_YAML"].startswith("proxmox:")
    # Saving the same again restarts nothing.
    again = await hq.http.put("/api/lab/setup", json={"inventory": INVENTORY + "extra: 1\n"})
    assert again.json()["recreated"] == []


async def test_ssh_key_goes_only_to_write_instances_with_ssh(hq, docker, sealed):
    await hq.http.post("/api/lab/instances", json={"name": "lab-ops", "integrations": ["ssh"], "access": "write"})
    await hq.http.post("/api/lab/instances", json={"name": "lab-look", "integrations": ["ssh"], "access": "read"})
    r = await hq.http.post("/api/lab/setup/ssh-key", json={})
    assert r.status_code == 200, r.text
    setup = r.json()["setup"]
    assert setup["has_ssh_key"] and setup["ssh_public"].startswith("ssh-ed25519 ")
    assert "PRIVATE" not in json.dumps(r.json())
    assert r.json()["recreated"] == ["lab-ops"]
    with db.session() as s:
        stored = s.get(SystemSetting, lab.SETTING).value["ssh_private"]
    assert stored.startswith(wh.SEALED)
    ops, look = env_of(docker, "ahq-lab-ops"), env_of(docker, "ahq-lab-look")
    assert ops["LABTOOLS_SSH_KEY_DATA"].startswith("-----BEGIN OPENSSH PRIVATE KEY-----")
    assert "LABTOOLS_SSH_KEY_DATA" not in look
    assert (await hq.http.post("/api/lab/setup/ssh-key", json={})).status_code == 409
    assert (await hq.http.post("/api/lab/setup/ssh-key", json={"replace": True})).status_code == 200


async def test_scan_then_trust_host_keys(hq, docker):
    await hq.http.put("/api/lab/setup", json={"inventory": INVENTORY})
    docker.output = "\n".join([
        json.dumps({"host": "dhcp.home.arpa", "port": 22, "type": "ssh-ed25519", "fingerprint": "SHA256:aaa",
                    "known_hosts": "dhcp.home.arpa ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaaa"}),
        json.dumps({"host": "dns.home.arpa", "port": 2222, "error": "connection refused"}),
    ])
    r = await hq.http.post("/api/lab/setup/scan", json={})
    assert r.status_code == 200, r.text
    results = {x["host"]: x for x in r.json()["results"]}
    assert results["dhcp.home.arpa"]["state"] == "new" and results["dns.home.arpa"]["state"] == "error"
    scanner = [n for m, n in docker.calls if n.endswith("/wait")]
    assert scanner and not any(n.startswith("ahq-hostkeys") for n in docker.containers)  # removed afterwards

    t = await hq.http.post("/api/lab/setup/trust", json={"lines": [results["dhcp.home.arpa"]["known_hosts"]]})
    assert t.status_code == 200
    assert t.json()["setup"]["known_hosts"].startswith("dhcp.home.arpa ssh-ed25519")
    # A new key for the same host replaces the old one.
    known = lab.trust(t.json()["setup"]["known_hosts"], ["dhcp.home.arpa ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIbbb"])
    assert known.count("dhcp.home.arpa") == 1 and "bbb" in known
    assert lab.mark_known([results["dhcp.home.arpa"]], known)[0]["state"] == "changed"
    assert (await hq.http.post("/api/lab/setup/trust", json={"lines": ["junk"]})).status_code == 422


# --------------------------------------------------------------------------- compose instances


async def test_compose_instance_is_imported_then_taken_over(hq, docker, sealed):
    a = await hq.agent(name="Breaker", description="Watches the network")
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": "lab-network", "url": "http://lab-network:8820/mcp", "prefix_tools": False,
        "headers": {"Authorization": "Bearer from-the-token-loop"}})).json()
    await hq.http.put(f"/api/agents/{a['id']}", json={**a, "tool_server_ids": [srv["id"]]})
    key, public = lab.make_ssh_key()
    name = docker.add_lab_compose("lab-network", {
        "LABTOOLS_NAME": "lab-network", "LABTOOLS_INTEGRATIONS": "mikrotik,dns", "LABTOOLS_ACCESS": "read",
        "MIKROTIK_USER": "watch", "MIKROTIK_PASSWORD": "pw", "TECHNITIUM_TOKEN": "tt", "GRAYLOG_TOKEN": "not-its",
        "LAB_CA_FILE": "/etc/labtools/root_ca.crt", "TOKEN_FROM_AGENT_HQ": "1",
        "LABTOOLS_SSH_KEY": "/etc/labtools/ssh/id_ed25519", "LABTOOLS_SSH_KNOWN_HOSTS": "/etc/labtools/ssh/known_hosts"})
    docker.files[(name, "/etc/labtools/inventory.yaml")] = INVENTORY
    docker.files[(name, "/etc/labtools/ssh/id_ed25519")] = key
    docker.files[(name, "/etc/labtools/ssh/known_hosts")] = "dhcp.home.arpa ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIaaa\n"

    listed = (await hq.http.get("/api/resources")).json()
    assert {"name": "lab-network", "kind": "lab", "servers": ["lab-network"], "agents": ["Breaker"]} in listed["adoptable"]
    made = (await hq.http.post("/api/resources/adopt")).json()
    res = next(x for x in made if x["name"] == "lab-network")
    assert res["kind"] == "lab" and not res["managed"] and res["container"] == name
    assert res["lab"]["integrations"] == ["mikrotik", "dns"] and set(res["lab"]["env"]) == {
        "MIKROTIK_USER", "MIKROTIK_PASSWORD", "TECHNITIUM_TOKEN"}
    setup = (await hq.http.get("/api/lab")).json()["setup"]
    assert setup["inventory"] == INVENTORY and setup["ssh_public"] == public and setup["known_hosts"]
    assert [x["name"] for x in res["agents"]] == ["Breaker"]

    r = await hq.http.post(f"/api/resources/{res['id']}/take-over")
    assert r.status_code == 200, r.text
    assert r.json()["managed"] and name not in docker.containers
    env = env_of(docker, "ahq-lab-network")
    assert env["MIKROTIK_PASSWORD"] == "pw" and "GRAYLOG_TOKEN" not in env
    assert env["LAB_INVENTORY_YAML"] == INVENTORY
    header = wh.unseal(_server("lab-network").headers["Authorization"])
    assert header == f"Bearer {env['LABTOOLS_TOKEN']}" and "from-the-token-loop" not in header


async def test_adopted_instances_still_get_their_token_until_taken_over(hq, docker):
    from app import tool_tokens

    with db.session() as s:
        res = Resource(name="lab-old", kind="lab", managed=False, lab={"integrations": ["dns"], "access": "read"})
        s.add(res)
        s.flush()
        s.add(ToolServer(name="lab-old", url="http://lab-old:8820/mcp", resource_id=res.id))
        mine = Resource(name="lab-new", kind="lab", managed=True, lab={"integrations": ["dns"], "access": "read"})
        s.add(mine)
        s.flush()
        s.add(ToolServer(name="lab-new", url="http://lab-new:8820/mcp", resource_id=mine.id))
        s.commit()
    seen = []

    async def fake_one(srv, d, client):
        seen.append(srv.name)
        return "skipped"

    import unittest.mock as um

    with um.patch.object(tool_tokens, "ensure_one", fake_one):
        await tool_tokens.ensure(resources.docker())
    assert "lab-old" in seen and "lab-new" not in seen
