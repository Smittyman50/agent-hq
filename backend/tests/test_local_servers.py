"""Local model servers shared by several agents (seen 2026-12-03: Scarlett and Mainframe on
Basalt, one GPU). A request waiting for its provider slot must not use up its time limit,
and a request Agent HQ gives up on must close its stream so the server stops generating."""

from __future__ import annotations

import asyncio
import contextlib

import pytest
from pydantic_ai import Agent, ModelResponse, TextPart
from pydantic_ai.exceptions import ModelRequestTimeout
from pydantic_ai.models.function import AgentInfo, FunctionModel

from app import slots, speed
from app.llm import StreamedRequests
from app.models import AgentDef
from app.runtime import limit_settings


class FakeRedis:
    def __init__(self):
        self.d = {}

    async def get(self, k):
        return self.d.get(k)

    async def set(self, k, v):
        self.d[k] = v


def slow_model(delay: float):
    async def answer(messages, info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(delay)
        return ModelResponse(parts=[TextPart("done")])
    return FunctionModel(answer, model_name="slow")


async def test_a_fixed_limit_is_enforced_by_the_timed_model():
    r = FakeRedis()
    m = speed.TimedModel(slow_model(2.0), redis=r, provider_id="p", model="m",
                         max_output_tokens=None, enforce=False, fixed=0.2)
    with pytest.raises(ModelRequestTimeout):
        await Agent(m).run("go")
    m = speed.TimedModel(slow_model(0.1), redis=r, provider_id="p", model="m",
                         max_output_tokens=None, enforce=False, fixed=1.0)
    assert (await Agent(m).run("go")).output == "done"
    # The main model leaves the fixed limit to the timed model; side jobs still get it.
    a = AgentDef(name="a", model="m", request_timeout_s=420)
    assert "request_timeout" not in limit_settings(a, timed=True)
    assert limit_settings(a)["request_timeout"] == 420


async def test_waiting_for_a_slot_does_not_use_up_the_time_limit(monkeypatch):
    @contextlib.asynccontextmanager
    async def busy_server(provider_id, limit, timeout=None):
        await asyncio.sleep(0.5)  # another agent's request holds the only slot
        yield

    monkeypatch.setattr(slots, "slot", busy_server)
    m = speed.timed(slots.SlotLimitedModel(slow_model(0.1), "p", 1), redis=FakeRedis(),
                    provider_id="p", model="m", max_output_tokens=None, enforce=False, fixed=0.3)
    assert isinstance(m, slots.SlotLimitedModel) and isinstance(m.wrapped, speed.TimedModel)
    assert (await Agent(m).run("go")).output == "done"


def streaming_server(log: list[str], delay: float = 0.0):
    async def stream(messages, info: AgentInfo):
        log.append("open")
        try:
            for word in ("all ", "of ", "it"):
                await asyncio.sleep(delay)
                yield word
        finally:
            log.append("closed")

    async def no_plain_requests(messages, info):
        raise AssertionError("sent as a plain request")

    return FunctionModel(no_plain_requests, stream_function=stream, model_name="local")


async def test_requests_are_streamed_and_return_the_whole_answer():
    log: list[str] = []
    out = await Agent(StreamedRequests(streaming_server(log))).run("go")
    assert out.output == "all of it"
    assert log == ["open", "closed"]


async def test_giving_up_closes_the_stream():
    log: list[str] = []
    m = speed.TimedModel(StreamedRequests(streaming_server(log, delay=1.0)), redis=FakeRedis(),
                         provider_id="p", model="m", max_output_tokens=None, enforce=False, fixed=0.2)
    with pytest.raises(ModelRequestTimeout):
        await Agent(m).run("go")
    assert log == ["open", "closed"]  # the server sees the client go away
