"""Replying to one agent's message in a huddle, from the web chat, Telegram or Discord."""

from __future__ import annotations

from pydantic_ai import ModelResponse, TextPart
from sqlmodel import select

from app import db, huddles, learning
from app.models import Message, NoticeDelivery, Role, Thread

from .conftest import SCRIPTS, _last_prompt
from .test_discord import _mid as _discord_mid
from .test_discord import _paired as _discord_paired
from .test_discord import dc  # noqa: F401
from .test_goal_huddle import _setup
from .test_huddle_router import ASKED, _notes, _routed, _until
from .test_huddles import SEEN, _crew, _thread
from .test_notifications import _channel, _paired, tg  # noqa: F401

LONG = "Findings. " + "word " * 2400


def _long(messages, info):
    SEEN.setdefault("long", []).append({"prompt": _last_prompt(messages)})
    return ModelResponse(parts=[TextPart(LONG if len(SEEN["long"]) == 1 else "long again")])


SCRIPTS["h-long"] = _long


def _last(hq, tid, role=Role.agent) -> Message:
    return [m for m in hq.messages(tid) if m.role == role][-1]


async def _send(hq, tid, text, **body):
    r = await hq.http.post(f"/api/threads/{tid}/messages", json={"content": text, **body})
    assert r.status_code == 202, r.text
    return r.json()


async def _answered_by_scarlett(hq):
    """A huddle Duke leads, where Scarlett has answered. Returns the crew, chat and her message."""
    await hq.start_worker()
    duke, scarlett, snake, t = await _crew(hq)
    await _send(hq, t["id"], "@Scarlett what's new?")
    await hq.wait_agent_replies(t["id"], 1)
    return duke, scarlett, snake, t, _last(hq, t["id"])


async def test_a_reply_goes_to_the_agent_it_answers(hq):
    duke, scarlett, _, t, said = await _answered_by_scarlett(hq)
    r = await _send(hq, t["id"], "and in Europe?", reply_to=said.id)
    assert r["agent_id"] == scarlett["id"]
    assert await hq.wait_agent_replies(t["id"], 2) == ["scarlett here", "scarlett here"]
    # She's told what it's about, and the chat can show it.
    prompt = SEEN["scarlett"][-1]["prompt"]
    assert '[The user is replying to your message: "scarlett here"]' in prompt
    assert huddles.own_message(prompt) == "and in Europe?"  # what memory is searched with
    mine = _last(hq, t["id"], Role.user)
    assert mine.meta["reply_to"] == {"message_id": said.id, "agent_id": scarlett["id"],
                                     "agent": "Scarlett", "text": "scarlett here"}


async def test_a_mention_in_a_reply_wins_and_hears_what_it_is_about(hq):
    _, _, snake, t, said = await _answered_by_scarlett(hq)
    r = await _send(hq, t["id"], "@Snake Eyes can you check this?", reply_to=said.id)
    assert r["agent_id"] == snake["id"]
    await hq.wait_agent_replies(t["id"], 2)
    assert "replying to Scarlett's message: \"scarlett here\"" in SEEN["snake"][-1]["prompt"]


async def test_a_reply_skips_the_router(hq):
    await hq.start_worker()
    _, _, snake, t = await _routed(hq, "Duke | no")
    await _send(hq, t["id"], "@Snake Eyes open the page")
    await hq.wait_agent_replies(t["id"], 1)
    r = await _send(hq, t["id"], "scroll down", reply_to=_last(hq, t["id"]).id)
    assert r["agent_id"] == snake["id"] and ASKED == [] and _notes(hq, t["id"]) == []
    await hq.wait_agent_replies(t["id"], 2)
    assert _last(hq, t["id"], Role.user).meta["reply_to"]["agent"] == "Snake Eyes"


async def test_a_reply_to_a_working_agent_is_left_for_its_next_action(hq):
    await hq.start_worker()
    _, _, _, t = await _crew(hq)
    ben = await hq.agent(name="Ben", model="fake:h-busy")
    await _send(hq, t["id"], "@Ben start")
    await hq.wait_agent_replies(t["id"], 1)
    said = _last(hq, t["id"])
    await _send(hq, t["id"], "@Ben dig deeper")
    await _until(lambda: any(j.assignee_agent_id == ben["id"] and j.status == "running" for j in hq.jobs()))
    r = await _send(hq, t["id"], "check the dates too", reply_to=said.id)
    assert r["agent_id"] == ben["id"]
    meta = _last(hq, t["id"], Role.user).meta
    assert meta["steer"]["agent"] == "Ben" and meta["reply_to"]["message_id"] == said.id
    from app import steering
    from app.models import SteeringMessage
    with db.session() as s:
        row = s.exec(select(SteeringMessage)).one()
    text = steering.entry(row)["text"]
    assert text == '[The user is replying to your message: "busy done"]\ncheck the dates too'
    await hq.wait_agent_replies(t["id"], 2)


async def test_a_reply_to_an_agent_that_left_goes_to_the_lead(hq):
    duke, scarlett, _, t, said = await _answered_by_scarlett(hq)
    await hq.http.delete(f"/api/threads/{t['id']}/members/{scarlett['id']}")
    r = await _send(hq, t["id"], "one more thing", reply_to=said.id)
    assert r["agent_id"] == duke["id"]
    await hq.wait_agent_replies(t["id"], 2)
    note = [m for m in hq.messages(t["id"]) if (m.meta or {}).get("kind") == "reply_moved"]
    assert len(note) == 1 and "You replied to Scarlett" in note[0].content and "Duke gets" in note[0].content
    assert not huddles.is_member(_thread(t["id"]), scarlett["id"])  # it doesn't bring her back
    assert "replying to Scarlett's message" in SEEN["duke"][-1]["prompt"]


async def test_what_can_be_replied_to(hq):
    duke, _, _, t, said = await _answered_by_scarlett(hq)
    mine = _last(hq, t["id"], Role.user)
    other = await hq.thread(duke["id"])
    for tid, mid in ((t["id"], mine.id), (t["id"], "nope"), (other["id"], said.id)):
        r = await hq.http.post(f"/api/threads/{tid}/messages", json={"content": "x", "reply_to": mid})
        assert r.status_code == 422, r.text


async def test_goal_huddles_have_no_replies(hq):
    lead, breaker, _, g = await _setup(hq)
    huddles.add_member(g.thread_id, breaker["id"])
    m = await hq.runtime.save_message(g.thread_id, Role.agent, "Which card?", agent_id=breaker["id"])
    with db.session() as s:
        assert huddles.replied_to(s.get(Thread, g.thread_id), m.id) is None
    assert (await hq.http.get(f"/api/threads/{g.thread_id}/goal")).json() == {"goal_id": g.id}
    t = await hq.thread(lead["id"])
    assert (await hq.http.get(f"/api/threads/{t['id']}/goal")).json() == {"goal_id": None}


async def test_a_correction_is_about_the_message_it_answers(hq, monkeypatch):
    _, _, _, t, said = await _answered_by_scarlett(hq)
    await _send(hq, t["id"], "@Duke hello")
    await hq.wait_agent_replies(t["id"], 2)
    looked = []
    monkeypatch.setattr(learning, "schedule", lambda job_id, *a, **kw: looked.append(job_id))
    monkeypatch.setattr(learning, "get_settings", lambda: {"reflect": "auto", "on_correction": True,
                                                           "wait_minutes": 1})
    learning.user_said(t["id"], "No, use the TrueNAS share instead", said)
    learning.user_said(t["id"], "No, use the TrueNAS share instead")
    assert looked == [said.meta["job_id"], _last(hq, t["id"]).meta["job_id"]]
    assert looked[0] != looked[1]


# --------------------------------------------------------------------------- chat channels


async def test_telegram_replies_reach_the_agent_by_any_part_of_its_answer(hq, tg):  # noqa: F811
    SEEN.clear()
    duke = await hq.agent(name="Duke", model="fake:h-duke")
    long = await hq.agent(name="Scarlett", model="fake:h-long")
    ch = await _paired(hq, tg, default_agent_id=duke["id"])
    await hq.start_worker()
    tg.push(tg.user_message("@Scarlett research this"))
    await _until(lambda: len([m for m in tg.sent() if "word word" in m["text"]]) >= 4)
    await hq.wait_agent_replies(_channel(ch["id"]).chat_thread_id, 1)
    parts = [m for m in tg.sent() if "word word" in m["text"]]
    tid = _channel(ch["id"]).chat_thread_id
    # Every part is recorded; the log shows the answer once.
    with db.session() as s:
        rows = s.exec(select(NoticeDelivery).where(NoticeDelivery.notice_id != "")).all()
        split = [r for r in rows if r.message_id in {str(p["message_id"]) for p in parts}]
    assert len(split) == len(parts) and [r.status for r in split].count("sent") == 1
    log = (await hq.http.get(f"/api/notifications/channels/{ch['id']}/log")).json()
    assert len([r for r in log if r["kind"] == "agent_reply"]) == 1
    # A reply to the first part, which used to start a message to the default agent.
    tg.push(tg.user_message("go on", reply_to=parts[0]["message_id"]))
    await _until(lambda: [m for m in tg.sent() if "long again" in m["text"]])
    assert "The user is replying to your message" in SEEN["long"][-1]["prompt"]
    assert "duke" not in SEEN
    assert _last(hq, tid).agent_id == long["id"]
    # A message that isn't a reply still goes to the lead.
    tg.push(tg.user_message("thanks all"))
    await _until(lambda: [m for m in tg.sent() if "duke here" in m["text"]])


async def test_discord_replies_reach_the_agent(hq, dc):  # noqa: F811
    SEEN.clear()
    duke = await hq.agent(name="Duke", model="fake:h-duke")
    await hq.agent(name="Scarlett", model="fake:h-scarlett")
    await _discord_paired(hq, dc, default_agent_id=duke["id"])
    await hq.start_worker()
    dc.dm("@Scarlett hello")
    mid = await _discord_mid(dc, "agent_reply")
    dc.dm("go on", reply_to=mid)
    await _until(lambda: len(SEEN.get("scarlett", [])) == 2)
    assert "duke" not in SEEN
