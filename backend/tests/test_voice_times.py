"""How long each part of a spoken answer took (app/voice_times.py)."""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from pydantic_ai import ModelResponse, TextPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel

from app import voice_times
from app.llm import register_model_factory
from app.models import Role

from .conftest import _tool_returns
from .test_telemetry import EXPORTER, tracing  # noqa: F401  # a process has one tracer provider: share it


async def _plain(messages, info):
    return ModelResponse(parts=[TextPart("Servers")])


@pytest.fixture
async def talk(hq):
    """ask(text): asks aloud, and gives the job once it's answered."""
    async def answer(messages, info):
        if "tools" in str(messages) and not _tool_returns(messages):
            await asyncio.sleep(0.1)
            yield {0: DeltaToolCall(name="list_agents", json_args="{}")}
            return
        await asyncio.sleep(0.4)
        yield "All three are up. "
        await asyncio.sleep(0.2)
        yield "Nothing else to say."
    register_model_factory("timed", lambda n: FunctionModel(_plain, stream_function=answer, model_name=n))
    a = await hq.agent(name="Duke", model="timed:quick")
    t = await hq.thread(a["id"])
    await hq.start_worker()

    async def ask(text: str, *, voice: bool = True):
        before = len([m for m in hq.messages(t["id"]) if m.role == Role.agent])
        await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": text, "voice": voice})
        for _ in range(200):
            if len([m for m in hq.messages(t["id"]) if m.role == Role.agent]) > before:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        EXPORTER.clear() if not voice else None
        return max((j for j in hq.jobs() if j.origin_thread_id == t["id"]), key=lambda j: j.created_at)
    EXPORTER.clear()
    return ask


async def _send(hq, job, **kw):
    """What the page sends: here as if the first sound came 0.3 s after the first sentence."""
    at = {k: float(v) for k, v in (await hq.broker.r.hgetall(f"ahq:voice:{job.id}")).items() if k not in ("trace", "model")}
    sent = job.created_at.timestamp() if job.created_at.tzinfo else at["asked"] - 0.2
    said = at["said"] + 0.02
    body = {"job_id": job.id, "listen": 0.8, "think": said - sent, "speak": 0.3, "ago": time.time() - said - 0.3,
            "heard": {"by": "parakeet on Syrinx", "ms": 150, "seconds": 2.5},
            "spoke": {"by": "zonos on Syrinx", "voice": "s:duke", "ms": 100, "chars": 18}, **kw}
    return await hq.http.post("/api/speech/times", json=body)


def _tree():
    """{name: (parent's name, seconds, span)} of the voice answer."""
    spans = EXPORTER.get_finished_spans()
    root = next(s for s in spans if s.name.startswith("voice answer"))
    mine = [s for s in spans if s.context.trace_id == root.context.trace_id]
    names = {s.context.span_id: s.name for s in mine}
    return root, {s.name: (names.get(s.parent.span_id) if s.parent else None, (s.end_time - s.start_time) / 1e9, s) for s in mine}


async def test_a_spoken_answer_is_a_trace_that_shows_what_it_waited_for(hq, talk, caplog):
    caplog.set_level(logging.INFO, "agent_hq.voice")
    job = await talk("How are my servers?")
    assert (await _send(hq, job)).status_code == 204
    root, tree = _tree()
    assert root.name == "voice answer Duke" and root.parent is None
    assert {k: v[0] for k, v in tree.items()} == {
        "voice answer Duke": None, "listening": root.name, "parakeet on Syrinx": "listening",
        "thinking": root.name, "getting ready": "thinking", "quick": "thinking",
        "speaking": root.name, "zonos on Syrinx": "speaking"}
    assert tree["listening"][1] == pytest.approx(0.8, abs=0.01) and tree["parakeet on Syrinx"][1] == pytest.approx(0.15, abs=0.01)
    assert 0.35 < tree["quick"][1] < 1.5  # to its first sentence, not to its end
    assert tree["speaking"][1] == pytest.approx(0.3, abs=0.01)
    # In the conversation's session, and linked to the turn that made it.
    turn = next(s for s in EXPORTER.get_finished_spans() if s.name == "turn Duke")
    assert root.links[0].context.span_id == turn.context.span_id
    assert all(v[2].attributes["session.id"] == job.origin_thread_id for v in tree.values())
    assert root.attributes["agent_hq.voice.listening_s"] == 0.8 and root.attributes["agent_hq.voice.model"] == "quick"
    assert root.attributes["input.value"].endswith("How are my servers?")
    assert "voice answer from Duke" in caplog.text and "parakeet on Syrinx" in caplog.text


async def test_tools_before_the_answer_are_shown_apart(hq, talk):
    job = await talk("Use your tools and tell me who is here")
    assert (await _send(hq, job)).status_code == 204
    _, tree = _tree()
    assert tree["working"][0] == "thinking" and tree["working"][1] > 0.09
    assert tree["quick"][1] > 0.55  # after a tool it's said once it's complete


def test_checking_the_reply_is_shown_apart():
    at = {"asked": "11", "answering": "14", "written": "15", "said": "17"}
    assert [(n, b - a) for n, a, b in voice_times._thinking(at, 10, 17)] == [
        ("getting ready", 1), ("working", 3), ("model", 1), ("checking the reply", 2)]


@pytest.mark.parametrize("at", [
    {}, {"asked": "11"}, {"asked": "x", "answering": "12", "said": "13"},
    {"asked": "5", "answering": "5", "said": "17"},     # asked before you spoke: you added to a running turn
    {"asked": "11", "answering": "12", "said": "30"},   # clocks apart
])
def test_times_that_do_not_fit_are_left_out(at):
    assert voice_times._thinking(at, 10, 17) == []


async def test_only_a_spoken_answer_can_be_reported(hq, talk):
    job = await talk("Hello", voice=False)
    assert not await hq.broker.r.exists(f"ahq:voice:{job.id}")
    body = {"job_id": job.id, "listen": 1, "think": 1, "speak": 1}
    assert (await hq.http.post("/api/speech/times", json=body)).status_code == 404
    assert (await hq.http.post("/api/speech/times", json={**body, "job_id": "none"})).status_code == 404
    assert (await hq.http.post("/api/speech/times", json={**body, "think": -1})).status_code == 422


async def test_times_that_are_gone_still_give_the_three_parts(hq, talk):
    job = await talk("How are my servers?")
    await hq.broker.r.delete(f"ahq:voice:{job.id}")
    r = await hq.http.post("/api/speech/times", json={"job_id": job.id, "listen": 1, "think": 2, "speak": 0.5})
    assert r.status_code == 204
    root, tree = _tree()
    assert set(tree) == {root.name, "listening", "thinking", "speaking"} and not root.links
