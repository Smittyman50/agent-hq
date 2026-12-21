"""Settings → System (app/live_settings.py): .env and conversation settings changed in the UI, in
effect in every process without a restart."""

from __future__ import annotations

import asyncio
import base64
import re
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from app import attachments as att
from app import config, context, live_settings
from app.config import settings
from app.models import ToolServer

ROOT = Path(__file__).resolve().parents[2]
URL = "/api/system/settings"


@pytest.fixture(autouse=True)
def put_back():
    yield
    live_settings.apply({})


async def item(hq, key: str) -> dict:
    return next(i for t in (await hq.http.get(URL)).json() for g in t["groups"] for i in g["items"] if i["key"] == key)


def test_every_one_is_a_setting_that_is_read_when_used():
    start = config.Settings()
    for i in live_settings.ITEMS.values():
        default = (live_settings._conversations(i, context.DEFAULTS) if i.key.startswith(live_settings.CONV)
                   else getattr(start, i.key))
        kept = live_settings._kept(i, live_settings._typed(i, default))
        assert live_settings._plain(i, kept) == default, i.key  # its own default is allowed
        assert len(i.help) > 30, f"{i.key} needs a tip: what it does, or when to change it"
        assert i.label and (i.kind != "choice" or i.choices)
    # Copied at import ("X = settings.foo" at the left margin), a saved value would never arrive.
    for f in (ROOT / "backend/app").rglob("*.py"):
        for m in re.finditer(r"^\w+[^\n=]*=[^\n]*\bsettings\.(\w+)", f.read_text(), re.M):
            assert m[1] not in live_settings.ITEMS, (f.name, m[0])


async def test_change_one_and_reset_it(hq):
    assert (await item(hq, "attachment_max_bytes")) | {"help": ""} == {
        "key": "attachment_max_bytes", "label": "Largest file", "help": "", "kind": "int", "unit": "MB", "min": 1, "max": 200,
        "choices": [], "none": "", "value": 25, "default": 25, "changed": False}
    r = await hq.http.put(URL, json={"attachment_max_bytes": 60, "handoff_timeout": 45, "auto_recreate_kinds": ["lab", "workbench"],
                                     "tools_on_demand": False, "timezone": " Europe/Berlin "})
    assert r.status_code == 200
    assert (settings.attachment_max_bytes, settings.handoff_timeout, settings.auto_recreate_kinds, settings.tools_on_demand,
            settings.timezone) == (60 * 1024 * 1024, 2700, "workbench,lab", False, "Europe/Berlin")
    now = await item(hq, "attachment_max_bytes")
    assert (now["value"], now["default"], now["changed"]) == (60, 25, True)
    assert (await item(hq, "auto_recreate_kinds"))["value"] == ["workbench", "lab"]
    await hq.http.put(URL, json={"attachment_max_bytes": None})
    assert settings.attachment_max_bytes == 25 * 1024 * 1024 and settings.handoff_timeout == 2700  # only that one
    assert not (await item(hq, "attachment_max_bytes"))["changed"]


async def test_env_is_what_it_starts_from(hq, monkeypatch):
    monkeypatch.setenv("AHQ_PLAN_MAX_STEPS", "12")
    config.reload_settings()
    assert (await item(hq, "plan_max_steps"))["value"] == 12
    await hq.http.put(URL, json={"plan_max_steps": 6})
    assert settings.plan_max_steps == 6 and (await item(hq, "plan_max_steps"))["default"] == 12
    await hq.http.put(URL, json={"plan_max_steps": None})
    assert settings.plan_max_steps == 12


@pytest.mark.parametrize("body,why", [
    ({"attachment_max_bytes": 500}, "Largest file: from 1 to 200 MB"), ({"attachment_max_files": 2.5}, "whole number"),
    ({"attachment_max_files": "ten"}, "a number is needed"), ({"tools_on_demand": 1}, "on or off"),
    ({"timezone": "Mars/Base"}, "use a name like"), ({"public_url": "agent-hq"}, "use a whole address"),
    ({"webhook_networks": "10.0.0.0/8, home"}, "'home' isn't an address"), ({"webhook_networks": ""}, "at least one"),
    ({"ocr_languages": "eng; rm -rf /"}, "Tesseract's codes"), ({"ocr_mode": "maybe"}, "choose from the list"),
    ({"db_url_raw": "sqlite://"}, "no setting 'db_url_raw'"), ({"secret_key": "x"}, "no setting 'secret_key'")])
async def test_a_wrong_value_saves_nothing(hq, body, why):
    r = await hq.http.put(URL, json={"plan_max_steps": 5, **body})
    assert r.status_code == 422 and why in r.json()["detail"]
    assert not (await item(hq, "plan_max_steps"))["changed"]


async def test_other_processes_pick_it_up(hq, monkeypatch):
    """A worker reads what was saved elsewhere; with the database away, it keeps what it has."""
    monkeypatch.setattr(live_settings, "REFRESH", 0.05)
    await hq.http.put(URL, json={"fresh_start": 70})
    settings.fresh_start, live_settings._applied = 40, {}  # as in a process that hasn't looked yet
    loop = asyncio.create_task(live_settings.loop())
    await asyncio.sleep(0.4)
    assert settings.fresh_start == 70
    monkeypatch.setattr(live_settings, "_saved", lambda: 1 / 0)
    await asyncio.sleep(0.2)
    assert settings.fresh_start == 70 and not loop.done()
    loop.cancel()


async def test_only_when_signed_in_and_it_is_recorded(hq):
    from sqlmodel import select

    from app import db
    from app.models import ConfigChange

    assert (await hq.anon.get(URL)).status_code == 401 and (await hq.anon.put(URL, json={})).status_code == 401
    await hq.http.put(URL, json={"session_max_days": 10})
    with db.session() as s:
        (row,) = s.exec(select(ConfigChange).where(ConfigChange.target_kind == "settings")).all()
    assert row.fields == ["session_max_days"] and row.actor_name == "tester"


async def test_a_bigger_file_goes_all_the_way(hq, tmp_path):
    """Upload, to a workbench over HTTP, and back: each had a limit of its own."""
    big = 40 * 1024 * 1024
    t = await hq.thread((await hq.agent(name="Kit"))["id"])

    async def upload():
        return await hq.http.post(f"/api/threads/{t['id']}/attachments", files=[("files", ("film.bin", b"\1" * big, "video/mp4"))])
    assert (await upload()).status_code == 413
    await hq.http.put(URL, json={"attachment_max_bytes": 60})
    assert (await upload()).status_code == 201
    (listed,) = (await hq.http.get(f"/api/threads/{t['id']}/attachments")).json()
    assert listed["size"] == big

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    code = (f"import sys; sys.path.insert(0, {str(ROOT / 'workbench')!r}); import workbench_mcp as w; "
            f"w.WORK.mkdir(parents=True, exist_ok=True); w.mcp.run(transport='http', host='127.0.0.1', port={port})")
    p = subprocess.Popen([sys.executable, "-c", code], env={"PATH": "/usr/bin:/bin", "WORKBENCH_DIR": str(tmp_path / "w"), "HOME": str(tmp_path)},
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                async with httpx.AsyncClient() as c:
                    await c.get(f"http://127.0.0.1:{port}/mcp")
                break
            except httpx.TransportError:
                await asyncio.sleep(0.2)
        srv = ToolServer(name="bench", transport="http", url=f"http://127.0.0.1:{port}/mcp")
        data = base64.b64encode(b"\1" * big).decode()
        await att._call(srv, "ahq_put_file", {"path": "film.bin", "data_b64": data}, t["id"])
        name, back = await att.fetch_file(srv, "film.bin", chat=t["id"])
        assert name == "film.bin" and len(back) == big
        await hq.http.put(URL, json={"attachment_max_bytes": 30})
        with pytest.raises(att.AttachmentError, match="40.0 MB, more than the 30 MB allowed"):
            await att.fetch_file(srv, "film.bin", chat=t["id"])
    finally:
        p.kill()
        p.wait()


async def test_conversation_settings_are_on_the_same_page(hq):
    """Kept where they were (app/context.py); the page and the old address see the same values."""
    old = "/api/conversations/settings"
    p = (await hq.http.post("/api/providers", json={"name": "Lab", "kind": "ollama", "base_url": "http://x:1"})).json()["id"]
    r = await hq.http.put(URL, json={"conversations.trigger_ratio": 60, "conversations.model": {"provider_id": p, "model": "tiny"},
                                     "conversations.huddle_agent_turns": 5})
    assert r.status_code == 200
    now = (await hq.http.get(old)).json()
    assert (now["trigger_ratio"], now["provider_id"], now["model"], now["huddle_agent_turns"]) == (0.6, p, "tiny", 5)
    assert now["huddle_router_model"] == "" and now["keep_ratio"] == 0.4
    await hq.http.put(old, json={"trigger_ratio": 0.55})
    ratio = await item(hq, "conversations.trigger_ratio")
    assert (ratio["value"], ratio["default"], ratio["changed"]) == (55, 75, True)
    await hq.http.put(URL, json={"conversations.trigger_ratio": None, "conversations.model": None})
    now = (await hq.http.get(old)).json()
    assert (now["trigger_ratio"], now["provider_id"], now["model"], now["huddle_agent_turns"]) == (0.75, None, "", 5)
    for bad, why in ((10, "from 30 to 95"), ("x", "a number")):
        r = await hq.http.put(URL, json={"conversations.trigger_ratio": bad, "fresh_start": 9})
        assert r.status_code == 422 and why in r.json()["detail"] and settings.fresh_start == 40
    r = await hq.http.put(URL, json={"conversations.model": {"provider_id": p, "model": " "}})
    assert r.status_code == 422 and "Summary model: choose a model" in r.json()["detail"]


async def test_tabs_and_what_only_some_need(hq):
    async def tabs() -> dict:
        return {t["id"]: [i["key"] for g in t["groups"] for i in g["items"]] for t in (await hq.http.get(URL)).json()}
    t = await tabs()
    assert list(t) == ["general", "conversations", "agents", "files", "desktops", "tools", "webhooks", "security"]
    assert t["security"] == ["session_idle_days", "session_max_days"]
    assert "conversations.local_window" not in t["conversations"]  # no Ollama provider
    await hq.http.post("/api/providers", json={"name": "Lab", "kind": "ollama", "base_url": "http://x:1"})
    assert "conversations.local_window" in (await tabs())["conversations"]
