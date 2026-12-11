"""Notification channels: Telegram end to end against a fake Bot API, routing rules, the
MQTT channel, pairing, decisions from a chat, replies into conversations and alerts."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from sqlmodel import select

from app import db, notifications
from app.config import reload_settings
from app.models import (ChannelInbound, Notice, NotificationChannel, Role, Thread, ToolApproval)

from .fake_telegram import GOOD_TOKEN, FakeTelegram

WB_DIR = Path(__file__).resolve().parents[2] / "workbench"


@pytest.fixture
async def tg(hq, monkeypatch):
    fake = FakeTelegram()
    fake.start()
    monkeypatch.setenv("AHQ_TELEGRAM_API_URL", fake.url)
    monkeypatch.setenv("AHQ_PUBLIC_URL", "http://hq.test")
    reload_settings()
    listeners = notifications.Listeners(hq.runtime, refresh=0.1)
    task = asyncio.create_task(listeners.run())
    fake.listeners = listeners
    yield fake
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    fake.stop()


async def _until(check, timeout: float = 15):
    for _ in range(int(timeout * 20)):
        got = check()
        if got:
            return got
        await asyncio.sleep(0.05)
    raise AssertionError("condition never held")


def _channel(cid: str) -> NotificationChannel:
    with db.session() as s:
        return s.get(NotificationChannel, cid)


async def _paired(hq, tg, user_id=42, **body) -> dict:
    r = await hq.http.post("/api/notifications/channels", json={
        "name": body.pop("name", "Phone"), "kind": "telegram", "token": GOOD_TOKEN, **body})
    assert r.status_code == 201, r.text
    ch = r.json()
    code = (await hq.http.post(f"/api/notifications/channels/{ch['id']}/pair")).json()
    assert code["link"] == f"https://t.me/hq_test_bot?start={code['code']}"
    n = len(tg.sent())
    tg.push(tg.user_message(f"/start {code['code']}", user_id=user_id))
    await _until(lambda: _channel(ch["id"]).paired)
    assert "Paired with Agent HQ" in (await tg.wait_sent(n + 1))[-1]["text"]
    return ch


def _last_to(tg, chat_id=42) -> dict:
    return [m for m in tg.sent() if str(m["chat_id"]) == str(chat_id)][-1]


async def test_channel_checks_the_token_and_never_shows_it(hq, tg, monkeypatch):
    monkeypatch.setenv("AHQ_SECRET_KEY", "test-secret-key-long-enough-for-fernet-derivation")
    reload_settings()
    bad = await hq.http.post("/api/notifications/channels",
                             json={"name": "Phone", "kind": "telegram", "token": "nope"})
    assert bad.status_code == 422 and "Unauthorized" in bad.text
    r = await hq.http.post("/api/notifications/channels",
                           json={"name": "Phone", "kind": "telegram", "token": GOOD_TOKEN})
    ch = r.json()
    assert r.status_code == 201 and ch["bot_username"] == "hq_test_bot" and ch["has_token"]
    assert GOOD_TOKEN not in r.text
    assert set(ch["routes"][0]["types"]) == set(notifications.DEFAULT_CHAT_TYPES)
    stored = _channel(ch["id"]).config["token"]
    assert stored != GOOD_TOKEN and stored.startswith("enc:")
    listed = await hq.http.get("/api/notifications/channels")
    assert GOOD_TOKEN not in listed.text
    # The test button needs someone paired first.
    assert (await hq.http.post(f"/api/notifications/channels/{ch['id']}/test")).status_code == 409


async def test_pairing_and_strangers(hq, tg):
    ch = await _paired(hq, tg)
    assert _channel(ch["id"]).paired[0]["user_id"] == "42"
    n = len(tg.sent())
    # Someone else: a wrong code, a chat, a button. Nothing happens and nothing is said back.
    tg.push(tg.user_message("/start WRONG", user_id=7))
    tg.push(tg.user_message("hello?", user_id=7))
    await _until(lambda: len(_inbound(ch["id"], "refused")) == 2)
    await asyncio.sleep(0.3)
    assert len(tg.sent()) == n
    # The test notice reaches the paired chat.
    r = await hq.http.post(f"/api/notifications/channels/{ch['id']}/test")
    assert r.status_code == 200, r.text
    assert "Test from Agent HQ" in _last_to(tg)["text"]


def _inbound(cid: str, kind: str) -> list[ChannelInbound]:
    with db.session() as s:
        return list(s.exec(select(ChannelInbound).where(ChannelInbound.channel_id == cid,
                                                        ChannelInbound.kind == kind)).all())


async def test_mqtt_channel_is_set_up_once_from_the_old_setting(hq):
    notifications.ensure_defaults()
    chans = (await hq.http.get("/api/notifications/channels")).json()
    [mqtt] = [c for c in chans if c["kind"] == "mqtt"]
    assert mqtt["enabled"] is False  # no AHQ_MQTT_URL in the tests
    assert mqtt["routes"][0]["types"] == [] and mqtt["decisions_allowed"] is False
    await hq.http.delete(f"/api/notifications/channels/{mqtt['id']}")
    notifications.ensure_defaults()
    assert not [c for c in (await hq.http.get("/api/notifications/channels")).json() if c["kind"] == "mqtt"]


async def test_mqtt_channel_publishes_the_same_json(hq, monkeypatch):
    import json
    import socket

    import aiomqtt
    from amqtt.broker import Broker as MqttBroker

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    broker = MqttBroker({"listeners": {"default": {"type": "tcp", "bind": f"127.0.0.1:{port}"}},
                         "plugins": {"amqtt.plugins.authentication.AnonymousAuthPlugin": {"allow_anonymous": True}}})
    await broker.start()
    try:
        monkeypatch.setenv("AHQ_MQTT_URL", f"mqtt://127.0.0.1:{port}")
        reload_settings()
        notifications.ensure_defaults()
        got = []
        async with aiomqtt.Client("127.0.0.1", port) as sub:
            await sub.subscribe("agent-hq/notifications", qos=1)
            from app import subagents

            assert await subagents.notify({"type": "goal_blocked", "goal_id": "g1", "title": "Backups",
                                           "agent": "Mainframe", "reason": "turn limit"})
            async with asyncio.timeout(10):
                async for msg in sub.messages:
                    got.append(json.loads(msg.payload))
                    break
        assert got[0]["type"] == "goal_blocked" and got[0]["reason"] == "turn limit" and "at" in got[0]
    finally:
        await broker.shutdown()


async def test_routing_by_type_agent_and_severity(hq, tg):
    breaker = await hq.agent(name="Breaker", model="fake:echo")
    await hq.agent(name="Mainframe", model="fake:echo")
    ch = await _paired(hq, tg)
    r = await hq.http.put(f"/api/notifications/channels/{ch['id']}", json={
        "name": "Phone", "kind": "telegram", "routes": [
            {"types": ["agent_alert"], "agent_ids": [breaker["id"]], "min_severity": "warning"}]})
    assert r.status_code == 200, r.text
    n = len(tg.sent())
    for agent, sev in (("Mainframe", "critical"), ("Breaker", "info"), ("Breaker", "critical")):
        await notifications.dispatch({"type": "agent_alert", "agent": agent, "severity": sev, "text": f"{agent} {sev}"})
    await notifications.dispatch({"type": "goal_blocked", "agent": "Breaker", "title": "x", "reason": "y"})
    sent = tg.sent()[n:]
    assert len(sent) == 1 and "Breaker critical" in sent[0]["text"] and sent[0]["text"].startswith("<b>🚨 Breaker")
    bad = await hq.http.put(f"/api/notifications/channels/{ch['id']}", json={
        "name": "Phone", "kind": "telegram", "routes": [{"types": ["nonsense"]}]})
    assert bad.status_code == 422


async def _approval_setup(hq, workdir):
    launch = ("import sys; sys.path.insert(0, %r); import workbench_mcp as w; "
              "w.WORK.mkdir(parents=True, exist_ok=True); w.ensure_venv(); w.mcp.run()") % str(WB_DIR)
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": "bench", "transport": "stdio", "command": sys.executable, "args": ["-c", launch],
        "env": {"WORKBENCH_DIR": str(workdir)}})).json()
    a = await hq.agent(name="Flint", model="fake:coder", tool_server_ids=[srv["id"]])
    return a, await hq.thread(a["id"])


async def test_tool_approval_from_telegram(hq, tg, tmp_path):
    await _paired(hq, tg)
    await hq.start_worker()
    _, t = await _approval_setup(hq, tmp_path / "bench")
    n = len(tg.sent())
    await hq.say(t["id"], "what is 6*7?")
    [msg] = (await tg.wait_sent(n + 1))[n:]
    assert "Flint wants to run run_python on bench" in msg["text"] and "print(6*7)" in msg["text"]
    buttons = msg["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["✅ Approve", "❌ Deny"]
    tg.push(tg.tap(msg, buttons[0]["callback_data"]))
    answer = (await tg.wait_sent(1, "answerCallbackQuery"))[-1]
    assert answer["text"] == "Approved."
    assert await hq.wait_agent_replies(t["id"], 1) == ["42"]
    edited = (await tg.wait_sent(1, "editMessageText"))[-1]
    assert edited["message_id"] == msg["message_id"] and "✅ Approved via Phone (Mike)" in edited["text"]
    assert "reply_markup" not in edited
    with db.session() as s:
        assert s.exec(select(ToolApproval)).one().status == "approved"
    # You answered from the chat, so the agent's answer follows you there.
    await _until(lambda: [m for m in tg.sent() if m["text"] == "<b>Flint</b>\n42"])
    # A second tap is told it's already decided.
    tg.push(tg.tap(msg, buttons[1]["callback_data"]))
    await _until(lambda: len(tg.sent("answerCallbackQuery")) == 2)
    assert "Approved via Phone" in tg.sent("answerCallbackQuery")[-1]["text"]


async def test_ui_decision_settles_the_chat_message_and_deny_by_reply(hq, tg, tmp_path):
    await _paired(hq, tg)
    await hq.start_worker()
    _, t = await _approval_setup(hq, tmp_path / "bench")
    n = len(tg.sent())
    await hq.say(t["id"], "what is 6*7?")
    [msg] = (await tg.wait_sent(n + 1))[n:]
    # A reply that isn't a decision gets a hint, and nothing is decided.
    tg.push(tg.user_message("hmm", reply_to=msg["message_id"]))
    await _until(lambda: "Use the buttons" in _last_to(tg)["text"])
    # "no, ..." denies with the rest as the note.
    tg.push(tg.user_message("no, not on a Friday", reply_to=msg["message_id"]))
    [reply] = await hq.wait_agent_replies(t["id"], 1)
    assert "denied" in reply and "not on a Friday" in reply
    with db.session() as s:
        a = s.exec(select(ToolApproval)).one()
    assert a.status == "denied" and a.note == "not on a Friday"
    # The next one is decided in the web UI: the chat message is edited all the same.
    await hq.say(t["id"], "again")
    (await tg.wait_sent(1, "editMessageText"))
    m2 = await _until(lambda: [m for m in tg.sent() if "wants to run" in m["text"]][1:])
    req = (await _until(lambda: _pending_approvals()))[0]
    r = await hq.http.post(f"/api/tool-approvals/{req.id}/decide", json={"approve": True})
    assert r.status_code == 200
    edits = await _until(lambda: [e for e in tg.sent("editMessageText") if e["message_id"] == m2[0]["message_id"]])
    assert "✅ Approved in Agent HQ" in edits[-1]["text"]


def _pending_approvals():
    with db.session() as s:
        return list(s.exec(select(ToolApproval).where(ToolApproval.status == "pending")).all())


async def test_decisions_off_sends_a_link_only(hq, tg, tmp_path):
    await _paired(hq, tg, decisions_allowed=False)
    await hq.start_worker()
    _, t = await _approval_setup(hq, tmp_path / "bench")
    n = len(tg.sent())
    await hq.say(t["id"], "what is 6*7?")
    [msg] = (await tg.wait_sent(n + 1))[n:]
    assert "reply_markup" not in msg and "Decide in Agent HQ: http://hq.test/requests/approvals" in msg["text"]
    tg.push(tg.user_message("yes", reply_to=msg["message_id"]))
    await _until(lambda: "Decisions are turned off" in _last_to(tg)["text"])
    assert _pending_approvals()
    await hq.http.post(f"/api/tool-approvals/{_pending_approvals()[0].id}/decide", json={"approve": False})
    await hq.wait_agent_replies(t["id"], 1)


async def test_chat_with_the_default_agent_and_reply_to_continue(hq, tg):
    duke = await hq.agent(name="Duke", model="fake:echo")
    ch = await _paired(hq, tg, default_agent_id=duke["id"])
    await hq.start_worker()
    tg.push(tg.user_message("status of the lab?"))
    reply = await _until(lambda: [m for m in tg.sent() if "You said: status of the lab?" in m["text"]])
    assert reply[0]["text"].startswith("<b>Duke</b>")
    assert tg.sent("setMessageReaction")  # 👍 on your message: it was taken
    tid = _channel(ch["id"]).chat_thread_id
    with db.session() as s:
        assert s.get(Thread, tid).agent_id == duke["id"]
    # Replying to the agent's message continues that conversation.
    tg.push(tg.user_message("and the NAS?", reply_to=reply[0]["message_id"]))
    await _until(lambda: [m for m in tg.sent() if "You said: and the NAS?" in m["text"]])
    users = [m.content for m in hq.messages(tid) if m.role == Role.user]
    assert users == ["status of the lab?", "and the NAS?"]
    # /new starts another conversation.
    tg.push(tg.user_message("/new"))
    await _until(lambda: _channel(ch["id"]).chat_thread_id != tid)


async def test_alert_tool_reaches_the_phone_and_a_reply_continues_it(hq, tg):
    await _paired(hq, tg)
    a = await hq.agent(name="Breaker", model="fake:alerter", can_alert=True)
    quiet = await hq.agent(name="Quiet", model="fake:alerter")
    await hq.start_worker()
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "gateway 1")
    assert await hq.wait_agent_replies(t["id"], 1) == ["alert sent"]
    alert = [m for m in tg.sent() if "WAN down" in m["text"]][0]
    assert alert["text"].startswith("<b>🚨 Breaker</b>") and f"http://hq.test/chat/{t['id']}" in alert["text"]
    assert any(m.meta.get("kind") == "agent_alert" for m in hq.messages(t["id"]))
    # Your reply lands in Breaker's conversation, and its answer comes back.
    tg.push(tg.user_message("reboot it?", reply_to=alert["message_id"]))
    await hq.wait_agent_replies(t["id"], 2)
    assert [m.content for m in hq.messages(t["id"]) if m.role == Role.user][-1] == "reboot it?"
    # Agents without the setting don't get the tool.
    t2 = await hq.thread(quiet["id"])
    await hq.say(t2["id"], "x")
    assert await hq.wait_agent_replies(t2["id"], 1) == ["I can't send alerts."]


async def test_alerts_are_rate_limited(hq, tg):
    await _paired(hq, tg)
    notifications.save_settings({"alerts_per_hour": 1})
    a = await hq.agent(name="Breaker", model="fake:alerter", can_alert=True)
    await hq.start_worker()
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "one")
    await hq.wait_agent_replies(t["id"], 1)
    await hq.say(t["id"], "two")
    assert (await hq.wait_agent_replies(t["id"], 2))[-1] == "alert refused"


async def test_reply_to_a_goal_question_goes_to_the_goal(hq, tg):
    duke = await hq.agent(name="Duke", model="fake:echo")
    await _paired(hq, tg)
    await hq.start_worker()
    t = await hq.thread(duke["id"])
    await notifications.dispatch({"type": "goal_question", "agent": "Duke", "title": "Backups",
                                  "question": "Which datastore?", "thread_id": t["id"]})
    q = [m for m in tg.sent() if "Duke needs you: Backups" in m["text"]][0]
    assert "Which datastore?" in q["text"] and "reply_markup" not in q
    tg.push(tg.user_message("the TrueNAS one", reply_to=q["message_id"]))
    assert await hq.wait_agent_replies(t["id"], 1) == ["You said: the TrueNAS one"]
    await _until(lambda: [m for m in tg.sent() if "You said: the TrueNAS one" in m["text"]])


async def test_only_one_listener_reads_a_bot(hq, tg):
    await _paired(hq, tg)
    second = notifications.Listeners(hq.runtime, refresh=0.1)
    task = asyncio.create_task(second.run())
    try:
        await asyncio.sleep(0.6)
        held = [t for _, t in second.tasks.values()]
        assert held and not any(t.done() for t in held)
        # The second one is waiting for the lock, not polling: updates are handled once.
        tg.push(tg.user_message("/help"))
        await _until(lambda: [m for m in tg.sent() if m["text"].startswith("Agent HQ")])
        await asyncio.sleep(0.3)
        assert len([m for m in tg.sent() if m["text"].startswith("Agent HQ")]) == 1
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_delivery_log(hq, tg):
    ch = await _paired(hq, tg)
    await hq.http.post(f"/api/notifications/channels/{ch['id']}/test")
    rows = (await hq.http.get(f"/api/notifications/channels/{ch['id']}/log")).json()
    assert rows[0]["direction"] == "out" and rows[0]["kind"] == "test" and rows[0]["status"] == "sent"
    assert any(r["direction"] == "in" and r["kind"] == "pairing" for r in rows)


async def test_old_notices_are_pruned(hq, tg):
    from datetime import datetime, timedelta, timezone

    from app.models import NoticeDelivery

    ch = await _paired(hq, tg)
    await hq.http.post(f"/api/notifications/channels/{ch['id']}/test")
    with db.session() as s:
        for n in s.exec(select(Notice)).all():
            n.created_at = datetime.now(timezone.utc) - timedelta(days=40)
            s.add(n)
        s.commit()
    assert notifications.prune() == 1
    with db.session() as s:
        assert not s.exec(select(Notice)).all() and not s.exec(select(NoticeDelivery)).all()


async def test_deleting_an_agent_cleans_up_its_channels(hq, tg):
    duke = await hq.agent(name="Duke", model="fake:echo")
    ch = await _paired(hq, tg, default_agent_id=duke["id"], routes=[
        {"types": ["agent_alert"], "agent_ids": [duke["id"]]}, {"types": ["tool_approval"]}])
    await hq.http.put(f"/api/agents/{duke['id']}", json={**duke, "enabled": False})
    r = await hq.http.delete(f"/api/agents/{duke['id']}/permanent")
    assert r.status_code == 204, r.text
    row = _channel(ch["id"])
    assert row.default_agent_id is None and row.chat_thread_id is None
    rules = (await hq.http.get("/api/notifications/channels")).json()[-1]["routes"]
    # The rule that named only Duke is off, not widened to every agent.
    assert [(r["types"], r["agent_ids"], r["enabled"]) for r in rules] == [
        (["agent_alert"], [], False), (["tool_approval"], [], True)]


def test_the_bot_token_never_reaches_the_logs(caplog):
    import logging

    import app.channels.telegram  # noqa: F401  (installs the filter)

    with caplog.at_level(logging.INFO, logger="httpx"):
        logging.getLogger("httpx").info('HTTP Request: POST %s "HTTP/1.1 200 OK"',
                                        "https://api.telegram.org/bot123456:AAH-secret_x/getUpdates")
    assert "AAH-secret_x" not in caplog.text and "/bot<token>/getUpdates" in caplog.text


# --------------------------------------------------------------------------- agent topics

GROUP = -1001234


async def _paired_in_group(hq, tg, **body) -> dict:
    r = await hq.http.post("/api/notifications/channels", json={
        "name": "HQ group", "kind": "telegram", "token": GOOD_TOKEN, **body})
    ch = r.json()
    code = (await hq.http.post(f"/api/notifications/channels/{ch['id']}/pair")).json()
    tg.push(tg.user_message(f"/start@hq_test_bot {code['code']}", chat_id=GROUP))
    await _until(lambda: _channel(ch["id"]).paired)
    assert _channel(ch["id"]).paired[0]["chat_id"] == str(GROUP)
    # The reply goes out after the pairing is saved: wait for it, so a test that counts
    # messages next doesn't take it for the answer to its own command.
    await _until(lambda: [m for m in tg.sent() if "Paired with Agent HQ" in m["text"]])
    return ch


def _topics(cid: str) -> dict[str, dict]:
    return {t["name"]: t for t in _channel(cid).topics or []}


async def test_topics_give_each_agent_its_own_thread(hq, tg):
    duke = await hq.agent(name="Duke", model="fake:echo")
    breaker = await hq.agent(name="Breaker", model="fake:echo")
    ch = await _paired_in_group(hq, tg, default_agent_id=duke["id"])
    await hq.start_worker()
    # /topics in General makes one per agent.
    n = len(tg.sent())
    tg.push(tg.user_message("/topics", chat_id=GROUP))
    made = (await tg.wait_sent(n + 1))[-1]
    assert "Made a topic for Breaker, Duke" in made["text"] and "message_thread_id" not in made
    assert [p["name"] for p in tg.sent("createForumTopic")] == ["Breaker", "Duke"]
    topics = _topics(ch["id"])
    bt = int(topics["Breaker"]["topic_id"])
    # Writing in Breaker's topic talks to Breaker, and the answer comes back to that topic.
    tg.push(tg.user_message("check the switches", chat_id=GROUP, topic=bt))
    reply = await _until(lambda: [m for m in tg.sent() if "You said: check the switches" in m["text"]])
    assert reply[0]["text"].startswith("<b>Breaker</b>") and reply[0]["message_thread_id"] == bt
    tid = _topics(ch["id"])["Breaker"]["thread_id"]
    with db.session() as s:
        assert s.get(Thread, tid).agent_id == breaker["id"]
    # General still goes to the default agent, in General.
    tg.push(tg.user_message("hello", chat_id=GROUP))
    hi = await _until(lambda: [m for m in tg.sent() if "You said: hello" in m["text"]])
    assert hi[0]["text"].startswith("<b>Duke</b>") and "message_thread_id" not in hi[0]
    # A reply to Breaker's answer, inside the topic, continues the same conversation.
    tg.push(tg.user_message("and the APs?", chat_id=GROUP, topic=bt, reply_to=reply[0]["message_id"]))
    await _until(lambda: [m for m in tg.sent() if "You said: and the APs?" in m["text"]])
    assert [m.content for m in hq.messages(tid) if m.role == Role.user] == ["check the switches", "and the APs?"]
    # /new in the topic starts another conversation with Breaker.
    tg.push(tg.user_message("/new", chat_id=GROUP, topic=bt))
    await _until(lambda: _topics(ch["id"])["Breaker"]["thread_id"] != tid)
    await _until(lambda: [m for m in tg.sent() if "New conversation with Breaker" in m["text"]])
    # Running /topics again makes nothing new.
    n = len(tg.sent())
    tg.push(tg.user_message("/topics", chat_id=GROUP))
    assert "already has a topic" in (await tg.wait_sent(n + 1))[-1]["text"]
    listed = next(c for c in (await hq.http.get("/api/notifications/channels")).json()
                  if c["id"] == ch["id"])["topics"]
    assert sorted(t["agent_name"] for t in listed) == ["Breaker", "Duke"]


async def test_agent_command_and_notices_go_to_the_agents_topic(hq, tg):
    duke = await hq.agent(name="Duke", model="fake:echo")
    await hq.agent(name="Breaker", model="fake:alerter", can_alert=True)
    ch = await _paired_in_group(hq, tg, default_agent_id=duke["id"])
    await hq.start_worker()
    n = len(tg.sent())
    tg.push(tg.user_message("/agent breaker", chat_id=GROUP, topic=77))
    ok = (await tg.wait_sent(n + 1))[-1]
    assert "now talks to Breaker" in ok["text"] and ok["message_thread_id"] == 77
    # Breaker's alert, raised from a conversation in the web UI, lands in its topic.
    breaker = _topics(ch["id"])["Breaker"]["agent_id"]
    t = await hq.thread(breaker)
    await hq.say(t["id"], "gateway 1")
    alert = await _until(lambda: [m for m in tg.sent() if "WAN down" in m["text"]])
    assert alert[0]["message_thread_id"] == 77 and alert[0]["chat_id"] == str(GROUP)
    # /agent outside a topic explains itself; an unknown name is refused.
    n = len(tg.sent())
    tg.push(tg.user_message("/agent breaker", chat_id=GROUP))
    assert "inside a topic" in (await tg.wait_sent(n + 1))[-1]["text"]
    tg.push(tg.user_message("/agent nobody", chat_id=GROUP, topic=77))
    assert "No enabled agent" in (await tg.wait_sent(n + 2))[-1]["text"]
    # /agent none hands the topic back to the default agent.
    tg.push(tg.user_message("/agent none", chat_id=GROUP, topic=77))
    await _until(lambda: not _channel(ch["id"]).topics)


async def test_a_deleted_topic_falls_back_to_general(hq, tg):
    await hq.agent(name="Breaker", model="fake:alerter", can_alert=True)
    ch = await _paired_in_group(hq, tg)
    await hq.start_worker()
    tg.push(tg.user_message("/agent Breaker", chat_id=GROUP, topic=88))
    await _until(lambda: _channel(ch["id"]).topics)
    tg.gone_topics.add(88)
    t = await hq.thread(_channel(ch["id"]).topics[0]["agent_id"])
    await hq.say(t["id"], "gateway 1")
    # The first try names the topic and is refused; the second goes to General.
    alert = await _until(lambda: [m for m in tg.sent() if "WAN down" in m["text"]][1:])
    assert alert[0]["chat_id"] == str(GROUP) and "message_thread_id" not in alert[0]


async def test_removing_topics_from_the_ui_and_by_deleting_the_agent(hq, tg):
    duke = await hq.agent(name="Duke", model="fake:echo")
    breaker = await hq.agent(name="Breaker", model="fake:echo")
    ch = await _paired_in_group(hq, tg, default_agent_id=duke["id"])
    tg.push(tg.user_message("/topics", chat_id=GROUP))
    await _until(lambda: len(_channel(ch["id"]).topics or []) == 2)
    d = _topics(ch["id"])["Duke"]
    r = await hq.http.delete(f"/api/notifications/channels/{ch['id']}/topics/{d['chat_id']}/{d['topic_id']}")
    assert r.status_code == 204 and list(_topics(ch["id"])) == ["Breaker"]
    await hq.http.put(f"/api/agents/{breaker['id']}", json={**breaker, "enabled": False})
    assert (await hq.http.delete(f"/api/agents/{breaker['id']}/permanent")).status_code == 204
    assert not _channel(ch["id"]).topics


async def test_topics_retries_and_carries_on_past_a_failure(hq, tg, monkeypatch):
    monkeypatch.setattr(notifications, "TOPIC_GAP", 0)
    monkeypatch.setattr(notifications, "TOPIC_RETRY", 0.05)
    for name in ("Alpha", "Bravo", "Charlie", "Delta"):
        await hq.agent(name=name, model="fake:echo")
    ch = await _paired_in_group(hq, tg)
    slow = {"ok": False, "error_code": 429, "description": "Too Many Requests: retry after 1",
            "parameters": {"retry_after": 0}}
    tg.topic_errors = {
        "Bravo": [slow, slow],  # rate-limited twice, made on the third try
        "Charlie": [{"ok": False, "error_code": 500, "description": "Internal Server Error"}] * 3,
    }
    n = len(tg.sent())
    tg.push(tg.user_message("/topics", chat_id=GROUP))
    text = (await tg.wait_sent(n + 1))[-1]["text"]
    assert "Made a topic for Alpha, Bravo, Delta" in text
    assert "Couldn't make a topic for Charlie (Internal Server Error)" in text
    assert "Send /topics again" in text and "admin" not in text  # not a permissions problem
    assert set(_topics(ch["id"])) == {"Alpha", "Bravo", "Delta"}
    # Again: only Charlie is tried.
    n = len(tg.sent())
    tg.push(tg.user_message("/topics", chat_id=GROUP))
    assert (await tg.wait_sent(n + 1))[-1]["text"].startswith("Made a topic for Charlie.")
    # A refusal (no Topics, not an admin) isn't retried and says what to check.
    await hq.agent(name="Echo", model="fake:echo")
    tg.topic_errors = {"Echo": [{"ok": False, "error_code": 400, "description": "Bad Request: the chat is not a forum"}]}
    n = len(tg.sent())
    tg.push(tg.user_message("/topics", chat_id=GROUP))
    text = (await tg.wait_sent(n + 1))[-1]["text"]
    assert "the chat is not a forum" in text and "bot is an admin" in text
    assert len([c for c in tg.sent("createForumTopic") if c["name"] == "Echo"]) == 1


async def test_chats_from_a_channel_are_named_like_any_other(hq, tg):
    from app import titles

    duke = await hq.agent(name="Duke", model="fake:echo")
    breaker = await hq.agent(name="Breaker", model="fake:echo")
    ch = await _paired_in_group(hq, tg, default_agent_id=duke["id"])
    tg.push(tg.user_message("/agent Breaker", chat_id=GROUP, topic=31))
    await _until(lambda: _channel(ch["id"]).topics)
    tg.push(tg.user_message("check the core switch uplinks please", chat_id=GROUP))
    tg.push(tg.user_message("look at the APs on floor two", chat_id=GROUP, topic=31))
    await _until(lambda: _channel(ch["id"]).chat_thread_id and _topics(ch["id"])["Breaker"]["thread_id"])
    with db.session() as s:
        general = s.get(Thread, _channel(ch["id"]).chat_thread_id)
        topic = s.get(Thread, _topics(ch["id"])["Breaker"]["thread_id"])
        # The default name, so the namer names them from what they're about.
        assert general.title == "Chat with Duke" and titles.needs_title(general)
        assert topic.title == "Chat with Breaker" and titles.needs_title(topic)
        # Chats from before this change get the default name back at start-up.
        old = Thread(agent_id=breaker["id"], title="HQ group: Breaker")
        mine = Thread(agent_id=breaker["id"], title="HQ group: switches")  # a name you gave it
        s.add(old)
        s.add(mine)
        s.commit()
        old_id, mine_id = old.id, mine.id
    assert titles.reset_channel_titles() == 1
    with db.session() as s:
        assert s.get(Thread, old_id).title == "Chat with Breaker"
        assert s.get(Thread, mine_id).title == "HQ group: switches"
