"""The reply shows in the chat while it's being written (app/live_reply.py)."""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import Agent, ModelResponse, TextPart
from pydantic_ai.exceptions import ModelAPIError, ModelEmptyResponseError, ModelHTTPError
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from app import live_reply, slots, speed
from app.llm import register_model_factory

from .conftest import _naming_the_chat, _tool_returns


class Sent:
    """A broker that keeps the drafts it's given."""
    def __init__(self):
        self.drafts: list[dict] = []

    async def draft(self, thread_id, **data):
        self.drafts.append(data)


def live(broker) -> live_reply.LiveReply:
    return live_reply.LiveReply(broker, thread_id="t", agent_id="a", job_id="j")


def scripted(stream, plain=None) -> FunctionModel:
    async def no_plain(messages, info):
        raise AssertionError("sent as a plain request")
    return FunctionModel(plain or no_plain, stream_function=stream, model_name="scripted")


async def look_then_answer(messages, info):
    if not _tool_returns(messages):
        yield "Let me check."
        yield {0: DeltaToolCall(name="note", json_args='{"text": "checked"}', tool_call_id="c1")}
        return
    for word in ("\n\n", "All ", "three ", "are ", "up."):
        yield word


async def plain(messages, info):  # what names the chat asks its own way
    return ModelResponse(parts=[TextPart("Servers" if _naming_the_chat(messages) else "plain")])


async def test_the_text_goes_out_in_order_and_whole(monkeypatch):
    monkeypatch.setattr(live_reply, "EVERY", 0)
    b = Sent()
    async def stream(messages, info):
        for word in ("\n", "One ", "two ", "three"):
            yield word
    out = await Agent(live_reply.LiveModel(scripted(stream), live(b))).run("go")
    assert out.output.strip() == "One two three"
    assert "".join(d["text"] for d in b.drafts) == "One two three"
    at = 0
    for d in b.drafts:
        assert d["at"] == at
        at += len(d["text"])
    assert [d["state"] for d in b.drafts][-2:] == ["writing", "written"]


async def test_pieces_are_held_back_but_never_lost(monkeypatch):
    monkeypatch.setattr(live_reply, "EVERY", 60)
    b = Sent()
    async def stream(messages, info):
        for n in range(200):
            yield f"{n} "
    await Agent(live_reply.LiveModel(scripted(stream), live(b))).run("go")
    assert len(b.drafts) == 2  # the first word at once, the rest when it was finished
    assert "".join(d["text"] for d in b.drafts).split() == [str(n) for n in range(200)]


async def test_trouble_sending_or_streaming_doesnt_lose_the_reply():
    class Down:
        async def draft(self, *a, **k):
            raise ConnectionError("valkey is away")
    async def stream(messages, info):
        yield "Still here"
    out = await Agent(live_reply.LiveModel(scripted(stream), live(Down()))).run("go")
    assert out.output == "Still here"

    # An account OpenAI doesn't stream this model to: asked the ordinary way instead.
    async def refused(messages, info):
        raise ModelHTTPError(400, "m", {"message": "Your organization must be verified to stream this model."})
        yield ""
    out = await Agent(live_reply.LiveModel(scripted(refused, plain), live(Sent()))).run("go")
    assert out.output == "plain"

    # A server that doesn't stream, or a model with nothing to say.
    async def silent(messages, info):
        raise ModelEmptyResponseError("m", "Streamed response ended without content or tool calls")
        yield ""
    out = await Agent(live_reply.LiveModel(scripted(silent, plain), live(Sent()))).run("go")
    assert out.output == "plain"

    # Trouble the server reports part way is still a server error to the run.
    async def breaks(messages, info):
        yield "Half"
        raise ModelAPIError("m", "engine stopped")
    with pytest.raises(ModelHTTPError) as e:
        await Agent(live_reply.LiveModel(scripted(breaks), live(Sent()))).run("go")
    assert e.value.status_code == 500 and "engine stopped" in str(e.value)


def test_the_slots_stay_outside():
    async def stream(messages, info):
        yield "x"
    m = slots.SlotLimitedModel(scripted(stream), "p", 4, per_model=("m", 2))
    m = live_reply.watch(m, live(Sent()))
    m = speed.timed(m, redis=None, provider_id="p", model="m", max_output_tokens=None)
    assert isinstance(m, slots.SlotLimitedModel) and m.per_model == ("m", 2) and m.limit == 4
    assert isinstance(m.wrapped, speed.TimedModel) and isinstance(m.wrapped.wrapped, live_reply.LiveModel)
    # Nothing to send to, or a model that can't stream: left as it is.
    only_plain = FunctionModel(plain)
    assert live_reply.watch(only_plain, live(Sent())) is only_plain
    assert live_reply.watch(m, None) is m


async def test_a_turn_shows_its_drafts_and_a_page_gets_them_whole(hq, monkeypatch):
    monkeypatch.setattr(live_reply, "EVERY", 0)
    go = asyncio.Event()

    async def stream(messages, info):
        async for piece in look_then_answer(messages, info):
            yield piece
            if piece == "three ":
                await go.wait()

    register_model_factory("live", lambda name: scripted(stream, plain))
    agent = await hq.agent(name="Duke", model="live:x")
    t = await hq.thread(agent["id"])
    await hq.start_worker()

    first, second = [], []
    async def watch(into: list, until: str):
        async for ev in hq.broker.events(t["id"]):
            into.append(ev)
            if ev["type"] == until:
                return
    page = asyncio.create_task(watch(first, "message_seen"))
    try:
        await hq.say(t["id"], "Are the servers up?")
        for _ in range(200):
            if any("three" in e.get("text", "") for e in first):
                break
            await asyncio.sleep(0.05)
        drafts = [e for e in first if e["type"] == "reply_draft"]
        assert drafts[0]["text"] == "Let me check." and drafts[0]["agent_id"] == agent["id"]
        assert any(e["state"] == "tools" for e in drafts)
        again = [e for e in drafts if e["at"] == 0]
        assert again[-1]["text"].startswith("All")  # started over after the tool
        assert not any("eid" in e or e.get("replay") for e in drafts)

        # A page that opens now gets what there is, in one piece.
        await asyncio.wait_for(watch(second, "reply_draft"), 5)
        assert second[-1]["at"] == 0 and second[-1]["text"] == "All three "
    finally:
        go.set()
        replies = await hq.wait_agent_replies(t["id"], 1)
        for _ in range(100):
            if any(e.get("state") == "over" for e in first):
                break
            await asyncio.sleep(0.05)
        page.cancel()
    assert replies[-1].strip() == "All three are up."
    kinds = ["message" if e["type"] == "message" and e["message"]["role"] == "agent" else e.get("state")
             for e in first]
    assert kinds.index("written") < kinds.index("message") < kinds.index("over")

    # Once it's over there's nothing left to show.
    pieces = [e async for e in _soon(hq.broker.events(t["id"]))]
    assert not any(e["type"] == "reply_draft" for e in pieces)


async def _soon(events):
    """What comes within half a second."""
    try:
        while True:
            yield await asyncio.wait_for(anext(events), 0.5)
    except (TimeoutError, StopAsyncIteration):
        return


def test_newest_joins_the_pieces_of_each_draft():
    def e(job, at, text, state="writing"):
        return {"job_id": job, "at": at, "text": text, "state": state}
    out = live_reply.newest([e("a", 0, "Let me look", "tools"), e("b", 0, "Mine "), e("a", 0, "It "),
                             e("c", 0, "gone"), e("a", 3, "works"), e("b", 5, "too"), e("c", 0, "", "over")])
    assert {d["job_id"]: d["text"] for d in out} == {"a": "It works", "b": "Mine too"}
