"""Running the sentry from Reports -> Sentry (app/sentry/deploy.py): its container made and
looked after through the Docker API like the local embedder, its database role created by
Agent HQ, and its run settings watched like its other settings (R2).

Docker is the fake engine from test_resources, with networks added."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from app import db, resources
from app.config import reload_settings, settings
from app.models import ConfigChange, SentryState
from app.sentry import deploy, roles
from sqlmodel import select

from .test_resources import FakeDocker
from .test_sentry import _browser, _findings, _ready, _sentry

IMAGE = "agent-hq-hq:latest"
TOKEN = "123456789:AAH" + "x" * 32
PW = "correct horse battery"


class SentryDocker(FakeDocker):
    """The fake engine, plus networks and stops."""

    def __init__(self) -> None:
        super().__init__(images=(IMAGE,))
        self.networks: dict[str, dict] = {}

    def handler(self, req: httpx.Request) -> httpx.Response:
        parts = req.url.path.strip("/").split("/")
        if parts[0] == "networks" and req.method == "POST" and parts[1] == "create":
            body = json.loads(req.content)
            self.networks[body["Name"]] = body
            self.calls.append(("POST", req.url.path))
            return httpx.Response(201, json={"Id": body["Name"]})
        if parts[0] == "networks" and req.method == "GET":
            n = self.networks.get(parts[1])
            return httpx.Response(200, json=n) if n else httpx.Response(404, json={"message": "no network"})
        return super().handler(req)


@pytest.fixture
def docker(monkeypatch):
    fake = SentryDocker()
    monkeypatch.setattr(resources, "docker",
                        lambda: resources.Docker(url="http://docker", transport=httpx.MockTransport(fake.handler)))
    monkeypatch.setenv("AHQ_SENTRY_IMAGE", IMAGE)
    reload_settings()
    yield fake
    reload_settings()


def _turn_on(**over) -> None:
    """Settings as deploy() saves them, without the database role (SQLite runs)."""
    deploy.save_config(enabled=True, telegram_token=TOKEN, telegram_chat="4242", port=9810, bind="0.0.0.0",
                       link="https://agent-hq.home.arpa", db_password="p" * 24, key="k" * 64, **over)


def _container(docker) -> dict:
    return docker.containers[deploy.CONTAINER]["body"]


async def test_turning_it_on_runs_its_container_apart_from_everything_else(hq, docker):
    _turn_on()
    await deploy.ensure()
    c = _container(docker)
    assert c["Cmd"] == ["python", "-m", "app.sentry"] and c["Image"] == IMAGE
    env = dict(e.split("=", 1) for e in c["Env"])
    assert env["AHQ_SENTRY_TELEGRAM_TOKEN"] == TOKEN and env["AHQ_SENTRY_TELEGRAM_CHAT"] == "4242"
    assert env["AHQ_SENTRY_KEY"] == "k" * 64 and env["AHQ_SENTRY_LINK"] == "https://agent-hq.home.arpa"
    assert "ahq_sentry" in env["AHQ_SENTRY_DB_URL"]
    hc = c["HostConfig"]
    # Its own network, made for it, and nothing an agent's container is on.
    assert hc["NetworkMode"] == "ahq-sentry" and "ahq-sentry" in docker.networks
    assert hc["NetworkMode"] not in (settings.resource_network, settings.workbench_network)
    assert hc["Mounts"] == [{"Type": "volume", "Source": "agent-hq_sentry-reports",
                             "Target": "/var/log/agent-hq-sentry", "ReadOnly": True}]
    assert hc["PortBindings"] == {"9810/tcp": [{"HostIp": "0.0.0.0", "HostPort": "9810"}]}
    assert hc["ReadonlyRootfs"] and hc["CapDrop"] == ["ALL"]
    assert deploy.get_state()["status"] == "starting"

    # Once it reports in, it's running.
    with db.session() as s:
        s.add(SentryState(key="heartbeat", value={"telegram": {"configured": True, "ok": True}},
                          updated_at=datetime.now(timezone.utc)))
        s.commit()
    assert (await deploy.ensure())["status"] == "running"


async def test_it_is_kept_running_and_moves_to_a_new_image(hq, docker):
    _turn_on()
    await deploy.ensure()
    docker.containers[deploy.CONTAINER]["State"]["Status"] = "exited"
    await deploy.ensure()
    assert docker.containers[deploy.CONTAINER]["State"]["Status"] == "running"
    del docker.containers[deploy.CONTAINER]
    await deploy.ensure()
    assert deploy.CONTAINER in docker.containers
    # A deploy rebuilt Agent HQ's image: the sentry is recreated on it.
    before = _container(docker)["Labels"]["agent-hq.spec"]
    import os

    os.environ["AHQ_SENTRY_IMAGE"] = "sha256:new"
    reload_settings()
    docker.calls.clear()
    await deploy.ensure()
    assert _container(docker)["Image"] == "sha256:new" and _container(docker)["Labels"]["agent-hq.spec"] != before
    # The old one was stopped before it was removed, so it could say it was stopping.
    stop = ("POST", f"/containers/{deploy.CONTAINER}/stop")
    delete = ("DELETE", f"/containers/{deploy.CONTAINER}")
    assert stop in docker.calls and delete in docker.calls
    assert docker.calls.index(stop) < docker.calls.index(delete)


async def test_a_sentry_from_an_older_compose_file_is_removed(hq, docker):
    docker.add_compose("sentry", [])
    _turn_on()
    await deploy.ensure()
    assert "agent-hq-sentry-1" not in docker.containers and deploy.CONTAINER in docker.containers


async def test_stopping_it_removes_the_container_and_keeps_its_findings(hq, docker):
    _turn_on()
    await deploy.ensure()
    await deploy.remove()
    assert deploy.CONTAINER not in docker.containers
    assert ("POST", f"/containers/{deploy.CONTAINER}/stop") in docker.calls   # so it can say goodbye
    assert deploy.get_config()["enabled"] is False and deploy.get_state()["status"] == "off"


async def test_secrets_are_kept_sealed(hq, docker, monkeypatch):
    monkeypatch.setenv("AHQ_SECRET_KEY", "a" * 44)
    reload_settings()
    _turn_on()
    from app.models import SystemSetting

    with db.session() as s:
        stored = s.get(SystemSetting, deploy.CONFIG_KEY).value
    for k in ("telegram_token", "db_password", "key"):
        assert stored[k] and stored[k] != deploy.secret(stored, k)
    assert deploy.secret(stored, "telegram_token") == TOKEN


async def test_changing_how_it_runs_other_than_from_your_browser_is_r2(hq, docker):
    sentry = await _ready(_sentry())
    await sentry.poll_once()
    _turn_on()   # Agent HQ itself (no signed-in browser): tampering
    [c] = [c for c in _changes() if c.target_kind == "sentry"]
    assert c.actor_kind == "system" and "telegram_token" in c.fields
    await sentry.poll_once()
    assert len(_findings("R2")) == 1


def _changes() -> list[ConfigChange]:
    with db.session() as s:
        return list(s.exec(select(ConfigChange).order_by(ConfigChange.id)).all())


async def test_the_api_is_browser_only_and_needs_your_password(hq, docker):
    assert (await hq.http.get("/api/sentry/service")).status_code == 403
    body = {"telegram_token": TOKEN, "telegram_chat": "4242", "port": 9810}
    async with _browser(hq) as b:
        view = (await b.get("/api/sentry/service")).json()
        assert view["enabled"] is False and view["docker"] is True
        assert (await b.put("/api/sentry/service", json=body)).status_code == 403
        r = await b.put("/api/sentry/service", json={**body, "password": PW})
        if settings.db_url.startswith("sqlite"):
            assert r.status_code == 422 and "Postgres" in r.json()["detail"]
            return
        assert r.status_code == 202, r.text
        assert r.json()["telegram_token_set"] and "telegram_token" not in r.json()
        await deploy.ensure()
        env = dict(e.split("=", 1) for e in _container(docker)["Env"])
        roles.check_login(env["AHQ_SENTRY_DB_URL"])   # Agent HQ made the role, and it signs in
        r = await b.post("/api/sentry/service/stop", json={"password": PW})
        assert r.status_code == 200 and deploy.CONTAINER not in docker.containers


async def test_bad_settings_are_refused(hq, docker):
    if settings.db_url.startswith("sqlite"):
        pytest.skip("these only exist on Postgres (settings are checked after it)")
    for bad, says in (({"telegram_token": "nope"}, "token"), ({"telegram_chat": "me"}, "chat ID"),
                      ({"port": 0}, "port"), ({"bind": "10.0.0.1"}, "reachable")):
        with pytest.raises(deploy.SetupError, match=says):
            await deploy.deploy(**{"telegram_token": TOKEN, "telegram_chat": "4242", "port": 9810,
                                   "bind": "0.0.0.0", "link": "", **bad})


def test_roles_sql_grants_what_agent_hq_grants():
    sql = (Path(__file__).resolve().parents[2] / "deploy" / "sentry" / "roles.sql").read_text()
    flat = re.sub(r"\s+", " ", re.sub(r"--[^\n]*", "", sql))
    for g in roles.GRANTS:
        assert re.sub(r"\s+", " ", g) + ";" in flat, g
