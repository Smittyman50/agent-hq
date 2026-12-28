"""Voice mode: a reply is spoken while it's being written (app/spoken.py)."""

from __future__ import annotations

import asyncio

from pydantic_ai import ModelResponse, TextPart
from pydantic_ai.messages import UserPromptPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from app import live_reply, spoken
from app.llm import register_model_factory

from .conftest import _naming_the_chat, _tool_returns


class Sent:
    def __init__(self):
        self.events: list[dict] = []

    r = None  # nowhere to keep times (app/voice_times.py): that never stops a reply

    async def draft(self, thread_id, **data):
        self.events.append(data)

    @property
    def said(self) -> list[str]:
        return [e["text"] for e in self.events if "text" in e]


def speaker(b) -> spoken.Speaker:
    s = spoken.Speaker(b, thread_id="t", agent_id="a", job_id="j", voice="v", model="m")
    s.begin()
    return s


async def write(s: spoken.Speaker, text: str, size: int = 3) -> None:
    for i in range(0, len(text), size):
        await s.write(text[i:i + size])


async def test_sentences_are_said_as_they_are_finished():
    b = Sent()
    s = speaker(b)
    await write(s, "Yes, all three are up. The backup")
    assert b.said == ["Yes, all three are up."]
    await write(s, " ran at 3.5 hours past midnight. Anything")
    assert b.said[1:] == ["The backup ran at 3.5 hours past midnight."]
    await write(s, " else?")
    await s.end(tools=False)
    assert len(b.said) == 2  # its end isn't sure yet
    await s.finish("Yes, all three are up. The backup ran at 3.5 hours past midnight. Anything else?")
    assert b.said[2:] == ["Anything else?"]
    assert b.events[-1]["done"] and b.events[0] == {
        "type": "reply_say", "agent_id": "a", "job_id": "j", "n": 1, "text": "Yes, all three are up.",
        "voice": "v", "model": "m"}


async def test_code_tables_and_sources_arent_read_out():
    b = Sent()
    s = speaker(b)
    text = ("Run this on **shockwave**.\n\n```bash\ndocker ps. Now\nuptime\n```\n\nThen look at these.\n\n"
            "| Name | State |\n|---|---|\n| hq | up |\n\nThat's it.\n\n**Sources**\n- [Docs](https://example.com/a)\n")
    await write(s, text, 1)
    await s.end(tools=False)
    await s.finish(text)
    assert b.said == ["Run this on shockwave.", "The code is in the chat.", "Then look at these.",
                      "The table is in the chat.", "That's it."]


async def test_after_a_tool_it_waits_for_the_final_reply():
    b = Sent()
    s = speaker(b)
    await write(s, "Let me look")
    await s.end(tools=True)
    assert b.said == ["Let me look."]
    s.begin()
    await write(s, "Two are down. No, wait. ")
    await s.end(tools=False)
    assert len(b.said) == 1
    s.begin()  # sent back by a check, and written again
    await write(s, "One is down. It's gitgard.")
    await s.end(tools=False)
    await s.finish("One is down. It's gitgard.")
    assert " ".join(b.said[1:]) == "One is down. It's gitgard."
    assert b.events[-1]["n"] == 3


async def test_a_long_reply_is_pointed_to():
    b = Sent()
    s = speaker(b)
    text = " ".join(f"This is sentence number {n} of quite a few." for n in range(200))
    await write(s, text, 40)
    await s.end(tools=False)
    await s.finish(text)
    assert b.said[-1] == "The rest is in the chat." and b.said.count(b.said[-1]) == 1
    assert sum(map(len, b.said)) < spoken.MOST + 100


def test_how_much_can_be_said():
    whole = lambda t: t[:spoken._whole(t)]  # noqa: E731
    assert whole("One. ") == "" and whole("One. T") == "One."
    assert whole("1. First") == "" and whole("1. First\n2. Sec") == "1. First\n"
    assert whole("See:\n```\na. B\n```") == "See:\n" and whole("See:\n```\na. B\n```\nX") == "See:\n```\na. B\n```\n"
    assert whole("| a |\n| b |\n") == "" and whole("| a |\n| b |\n\n") == "| a |\n| b |\n\n"


def test_less_thinking_unless_it_already_does_little():
    assert spoken.think_less("high") == spoken.think_less("") == spoken.think_less(None) == "less"
    assert spoken.think_less("off") is spoken.think_less("low") is None


async def test_a_turn_in_voice_mode(hq, monkeypatch):
    monkeypatch.setattr(live_reply, "EVERY", 0)
    prompts: list[str] = []

    async def stream(messages, info):
        prompts.append("\n".join(str(p.content) for m in messages for p in m.parts if isinstance(p, UserPromptPart)))
        if "look" in prompts[-1].rsplit("</turn-context>", 1)[-1] and not _tool_returns(messages):
            yield "I'll look."
            yield {0: DeltaToolCall(name="note", json_args='{"text": "x"}', tool_call_id="c1")}
            return
        for w in ("All ", "is ", "well. ", "Nothing ", "to ", "do."):
            yield w

    async def plain(messages, info):
        return ModelResponse(parts=[TextPart("Servers" if _naming_the_chat(messages) else "plain")])

    register_model_factory("live", lambda name: FunctionModel(plain, stream_function=stream, model_name=name))
    agent = await hq.agent(name="Duke", model="live:x")
    t = await hq.thread(agent["id"])
    await hq.start_worker()
    seen: list[dict] = []

    async def page():
        async for ev in hq.broker.events(t["id"]):
            seen.append(ev)
    watching = asyncio.create_task(page())

    async def ask(text: str, n: int, **kw) -> list[dict]:
        start = len(seen)
        r = await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": text, **kw})
        assert r.status_code == 202, r.text
        await hq.wait_agent_replies(t["id"], n)
        for _ in range(100):
            if any(e.get("state") == "over" for e in seen[start:]):
                break
            await asyncio.sleep(0.02)
        return [e for e in seen[start:] if e["type"] == "reply_say"]

    try:
        says = await ask("How are things?", 1, voice=True)
        assert [e.get("text") for e in says] == ["All is well.", "Nothing to do.", None]
        assert says[-1]["done"] and "voice" in says[0] and "eid" not in says[0]
        assert "talking with you by voice" in prompts[0]
        reply = hq.messages(t["id"])[-1]
        assert reply.meta["voice"] is True

        says = await ask("Have a look", 2, voice=True)
        assert [e["text"] for e in says[:-1]] == ["I'll look.", "All is well. Nothing to do."]
        assert says[0]["n"] < says[1]["n"]

        # Typed: nothing is said, and the model isn't told of a voice, not even an earlier one.
        assert await ask("How are things?", 3) == []
        assert "by voice" not in prompts[-1]
        assert "voice" not in hq.messages(t["id"])[-1].meta
        assert not hq.runtime._speakers and not hq.workers[0].rt._speakers
        # A page that opens now isn't told what was said.
        assert live_reply.newest([{"type": "reply_say", "job_id": "j", "n": 1, "text": "x"}]) == []
    finally:
        watching.cancel()
