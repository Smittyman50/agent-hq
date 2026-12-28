"""Huddles in voice mode: who a spoken message is for, and that everyone who answers is heard."""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel

from app import db, huddles, speech, speech_servers
from app.llm import register_model_factory
from app.models import AgentDef, JobStatus, Role, Thread

from .conftest import _naming_the_chat, _turn_context

CREW = [AgentDef(id=n, name=n) for n in ("Duke", "Scarlett", "Snake Eyes", "Hi-Tech", "Breaker")]


@pytest.mark.parametrize(("text", "who"), [
    ("Scarlett, what do you think?", ["Scarlett"]), ("Hey Scarlett, can you look?", ["Scarlett"]), ("Scarlett can you look?", ["Scarlett"]),
    ("Scarlet, can you look?", ["Scarlett"]), ("High tech, write a test.", ["Hi-Tech"]), ("Hi Hi-Tech, how are you?", ["Hi-Tech"]),
    ("Okay, snake eyes, open the page.", ["Snake Eyes"]), ("Duke and Scarlett, what's next?", ["Duke", "Scarlett"]),
    ("Duke, Scarlett, and Breaker, status please.", ["Duke", "Scarlett", "Breaker"]), ("What do you think, Duke?", ["Duke"]),
    ("What about you Scarlett?", ["Scarlett"]), ("Thanks, Duke.", ["Duke"]), ("That's right. Scarlett, go on.", ["Scarlett"]),
    # In passing: for whoever would answer anyway.
    ("Ask Scarlett to look it up.", []), ("Duke said it was raining.", []), ("Scarlett is right.", []), ("What did Duke find?", []),
    ("Can Hi-Tech do that?", []), ("What's the weather?", []), ("", []), ("I talked to the baker, and he said no.", []),
])
def test_who_a_spoken_message_is_for(text, who):
    assert huddles.spoken_to(text, CREW) == (who, False)


@pytest.mark.parametrize(("text", "all_"), [
    ("Everyone, what's your status?", True), ("Hey everybody, good morning.", True), ("Team, how are we doing?", True), ("What do you all think?", True),
    ("What do you think, everyone?", True), ("Good morning, team.", True), ("How are both of you?", True),
    ("Everyone is asleep.", False), ("The team meeting is at three.", False), ("Team meeting at three.", False), ("Tell everyone I said hi.", False),
])
def test_a_message_for_everyone(text, all_):
    assert huddles.spoken_to(text, CREW)[1] is all_


def test_only_a_name_set_off_by_a_comma_brings_someone_in():
    assert huddles.spoken_to("Breaker, can you join us?", CREW, sure=True)[0] == ["Breaker"]
    assert huddles.spoken_to("Breaker can wait.", CREW, sure=True)[0] == []


def test_a_mention_is_said_as_a_name():
    assert speech.speakable("@Scarlett, can you check? Mail me@example.com.") == "Scarlett, can you check? Mail me@example.com."


async def test_a_spoken_huddle(hq, monkeypatch):
    monkeypatch.setattr(speech_servers, "choose", lambda voice, model="": (voice or "stock", ""))
    notes: list[str] = []
    replies = {"duke": "All good. @Scarlett, anything to add?", "scarlett": "Nothing from me.", "snake": "Snake here."}

    def model(name):
        async def stream(messages, info):
            notes.append(_turn_context(messages))
            yield replies[name]

        async def plain(messages, info):
            return ModelResponse(parts=[TextPart("Crew" if _naming_the_chat(messages) else "plain")])
        return FunctionModel(plain, stream_function=stream, model_name=name)

    register_model_factory("say", model)
    duke = await hq.agent(name="Duke", model="say:duke", voice="v1", next_actions="off")
    scarlett = await hq.agent(name="Scarlett", model="say:scarlett", voice="v2", next_actions="off")
    snake = await hq.agent(name="Snake Eyes", model="say:snake", voice="v1", next_actions="off")
    t = await hq.thread(duke["id"])
    names = {duke["id"]: "Duke", scarlett["id"]: "Scarlett", snake["id"]: "Snake Eyes"}
    for a in (scarlett, snake):
        assert (await hq.http.post(f"/api/threads/{t['id']}/members", json={"agent_id": a["id"]})).status_code < 300
    await hq.start_worker()
    seen: list[dict] = []

    async def page():
        async for ev in hq.broker.events(t["id"]):
            seen.append(ev)
    watching = asyncio.create_task(page())

    async def ask(text: str, **kw) -> list[tuple[str, str]]:
        start, before = len(seen), len([m for m in hq.messages(t["id"]) if m.role == Role.agent])
        r = await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": text, "voice": True, **kw})
        assert r.status_code == 202, r.text
        quiet = 0
        for _ in range(500):
            await asyncio.sleep(0.02)
            new = [m for m in hq.messages(t["id"]) if m.role == Role.agent][before:]
            quiet = quiet + 1 if new and all(j.status == JobStatus.done for j in hq.jobs()) else 0
            if quiet > 5:
                break
        return [(names[e["agent_id"]], e["text"], e["voice"]) for e in seen[start:] if e["type"] == "reply_say" and "text" in e]

    try:
        # The lead answers, hands off, and the other one is heard too, in its own voice.
        said = await ask("How are we doing?")
        assert [(w, v) for w, _, v in said] == [("Duke", "v1"), ("Duke", "v1"), ("Scarlett", "v2")] or [w for w, _, _ in said] == ["Duke", "Scarlett"]
        assert said[0][1].startswith("Duke here. All good.")  # Snake Eyes has the same voice
        assert "Scarlett, anything to add?" in " ".join(x for _, x, _ in said) and said[-1][1] == "Nothing from me."
        assert all("one after another" in n for n in notes)
        # By name, and a follow-up stays with that agent; another name moves it.
        assert [w for w, _, _ in await ask("Scarlett, is the backup fine?")] == ["Scarlett"]
        assert hq.messages(t["id"])[-2].meta["spoken_to"] == [scarlett["id"]]
        assert [w for w, _, _ in await ask("And yesterday's?")] == ["Scarlett"]
        assert [w for w, _, _ in await ask("Snake eyes, your turn.")] == ["Snake Eyes"]
        # Talked over: for that one, unless you name another.
        assert [w for w, _, _ in await ask("Stop, that's enough.", over=scarlett["id"])] == ["Scarlett"]
        assert [w for w, _, _ in await ask("Snake Eyes, you go.", over=scarlett["id"])] == ["Snake Eyes"]
        everyone = await ask("Everyone, say hello.")
        assert {w for w, _, _ in everyone} >= {"Duke", "Scarlett", "Snake Eyes"}
        # Typed, a name alone still isn't a mention.
        r = await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": "Scarlett, hello?"})
        assert r.json()["agent_id"] == duke["id"]
    finally:
        watching.cancel()


async def test_a_follow_up_goes_back_to_the_lead_after_a_while(hq, monkeypatch):
    a, b = await hq.agent(name="Duke", model="fake:worker"), await hq.agent(name="Scarlett", model="fake:worker")
    t = await hq.thread(a["id"])
    await hq.http.post(f"/api/threads/{t['id']}/members", json={"agent_id": b["id"]})
    await hq.runtime.save_message(t["id"], Role.user, "Scarlett, hi", spoken_to=[b["id"]])
    await hq.runtime.save_message(t["id"], Role.agent, "Hi", agent_id=b["id"])
    with db.session() as s:
        thread = s.get(Thread, t["id"])
    assert huddles.talking_with(thread) == b["id"]
    monkeypatch.setattr(huddles, "STAYS", -1)
    assert huddles.talking_with(thread) is None
    monkeypatch.setattr(huddles, "STAYS", 180)
    await hq.runtime.save_message(t["id"], Role.agent, "And me", agent_id=a["id"])
    assert huddles.talking_with(thread) is None  # someone else spoke last
