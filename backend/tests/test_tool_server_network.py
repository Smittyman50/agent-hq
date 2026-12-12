"""Tool servers sit on a network of their own (docker-compose.yml, deploy/lab/compose.example.yml).

Agent HQ applies your approvals when an agent calls a tool through it. Anything that could
call a tool server directly would skip them, so the servers must be reachable only from hq
and the workers: never from the network agent desktops and open workbenches join
(AHQ_RESOURCE_NETWORK, agent-hq_default) or the workbench network.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from app.config import settings

ROOT = Path(__file__).resolve().parents[2]
MAIN = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
LAB = yaml.safe_load((ROOT / "deploy" / "lab" / "compose.example.yml").read_text())
TOOL_SERVERS = {"web-reader": MAIN, "mqtt-publisher": MAIN, **{name: LAB for name in LAB["services"]}}


def _networks(service: dict) -> set[str]:
    nets = service.get("networks", ["default"])  # no list: Compose puts it on default
    return set(nets if isinstance(nets, list) else nets.keys())


def test_tool_servers_are_only_on_the_tools_networks():
    assert len(TOOL_SERVERS) >= 6  # web reader, MQTT publisher, and the lab example's four instances
    for name, compose in TOOL_SERVERS.items():
        assert _networks(compose["services"][name]) == {"tools", "tools-out"}, name


def test_only_hq_and_workers_share_a_network_with_them():
    assert MAIN["networks"]["tools"] == {"internal": True}
    callers = {name for name, svc in MAIN["services"].items()
               if name not in TOOL_SERVERS and _networks(svc) & {"tools", "tools-out"}}
    assert callers == {"hq", "worker", "worker-desktop"}
    for name in callers:
        assert "tools-out" not in _networks(MAIN["services"][name]), name


def test_desktops_and_workbenches_are_not_on_the_tools_network():
    project = MAIN["name"]
    assert settings.resource_network == f"{project}_default"
    assert settings.workbench_network == f"{project}_workbench"
    for name in TOOL_SERVERS:
        assert not _networks(TOOL_SERVERS[name]["services"][name]) & {"default", "workbench"}, name
