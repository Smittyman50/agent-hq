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
    async def busy_server(provider_id, limit, timeout=None, **kw):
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


# --------------------------------------------------------------------------- one model at a time

async def test_one_model_at_a_time_shares_the_slots_within_a_model(hq):
    """Basalt on einstein: four slots, but only for the model that's loaded. Gemma's
    requests run together; Inkling's wait until they're done, then run together."""
    slots.use(hq.broker.r)
    log: list[tuple[str, str]] = []
    active: dict[str, int] = {"gemma": 0, "inkling": 0}
    peak = {"gemma": 0, "inkling": 0}

    async def job(model: str, delay: float = 0.0):
        await asyncio.sleep(delay)
        async with slots.slot("basalt", 4, model=model):
            assert active["gemma" if model == "inkling" else "inkling"] == 0, "two models at once"
            active[model] += 1
            peak[model] = max(peak[model], active[model])
            log.append(("start", model))
            await asyncio.sleep(0.4)
            active[model] -= 1

    await asyncio.gather(job("gemma"), job("gemma"), job("inkling", 0.1), job("inkling", 0.1))
    assert peak == {"gemma": 2, "inkling": 2}
    assert [m for _, m in log] == ["gemma", "gemma", "inkling", "inkling"]
    assert await slots.in_use("basalt") == 0


async def test_a_waiting_model_isnt_kept_out_by_a_busy_one(hq):
    """While Inkling waits, Gemma gets no new slots, even ones that are free."""
    slots.use(hq.broker.r)
    order: list[str] = []

    async def job(model: str, delay: float, hold: float):
        await asyncio.sleep(delay)
        async with slots.slot("basalt2", 4, model=model):
            order.append(model)
            await asyncio.sleep(hold)

    await asyncio.gather(job("gemma", 0.0, 0.6),    # running
                         job("inkling", 0.1, 0.2),  # waits for it
                         job("gemma", 0.3, 0.2))    # a free slot, but Inkling is waiting
    assert order == ["gemma", "inkling", "gemma"]


async def test_giving_up_while_waiting_stops_holding_the_running_model_back(hq):
    slots.use(hq.broker.r)

    async def holder():
        async with slots.slot("basalt3", 4, model="gemma"):
            await asyncio.sleep(0.8)

    async def impatient():
        await asyncio.sleep(0.1)
        with pytest.raises(TimeoutError):
            async with slots.slot("basalt3", 4, timeout=0.2, model="inkling"):
                pass

    async def another_gemma():
        await asyncio.sleep(0.5)  # after the Inkling request gave up
        async with asyncio.timeout(0.3):
            async with slots.slot("basalt3", 4, model="gemma"):
                pass

    await asyncio.gather(holder(), impatient(), another_gemma())


async def test_a_one_model_provider_wraps_its_models(hq):
    from app.llm import build_model_for

    p = (await hq.http.post("/api/providers", json={
        "name": "Basalt", "kind": "openai_compatible", "base_url": "http://einstein:8000/v1",
        "max_concurrent": 4, "one_model_at_a_time": True})).json()
    assert p["one_model_at_a_time"] is True
    m = build_model_for(p["id"], "gemma4", "test")
    assert isinstance(m, slots.SlotLimitedModel) and m.limit == 4 and m.model == "gemma4"
    assert isinstance(m.wrapped, StreamedRequests)
    # The timed model goes inside the slot and keeps the model it's for.
    t = speed.timed(m, redis=FakeRedis(), provider_id=p["id"], model="gemma4", max_output_tokens=None)
    assert isinstance(t.wrapped, speed.TimedModel) and t.model == "gemma4"
    # Updating without the field keeps it.
    p = (await hq.http.put(f"/api/providers/{p['id']}", json={
        "name": "Basalt", "kind": "openai_compatible", "base_url": "http://einstein:8000/v1"})).json()
    assert p["one_model_at_a_time"] is True


# --------------------------------------------------------------------------- per-model limits

async def test_each_model_gets_its_own_slots_on_a_one_model_provider(hq):
    """Basalt 0.7.1: Inkling 4, Gemma 2, Qwen4 1; anything else falls back to the provider's 4."""
    from app.llm import build_model_for

    p = (await hq.http.post("/api/providers", json={
        "name": "Basalt 0.7.1", "kind": "openai_compatible", "base_url": "http://einstein:8000/v1",
        "max_concurrent": 4, "one_model_at_a_time": True,
        "model_max_concurrent": {"inkling": 4, "gemma": 2, "qwen4": 1, "dropped": 0}})).json()
    assert p["model_max_concurrent"] == {"inkling": 4, "gemma": 2, "qwen4": 1}
    for model, n in (("inkling", 4), ("gemma", 2), ("qwen4", 1), ("other", 4)):
        m = build_model_for(p["id"], model, "test")
        assert isinstance(m, slots.SlotLimitedModel) and m.limit == n and m.model == model
    # Updating without the field keeps it; an empty map clears it.
    base = {"name": "Basalt 0.7.1", "kind": "openai_compatible", "base_url": "http://einstein:8000/v1"}
    p = (await hq.http.put(f"/api/providers/{p['id']}", json=base)).json()
    assert p["model_max_concurrent"]["qwen4"] == 1
    p = (await hq.http.put(f"/api/providers/{p['id']}", json={**base, "model_max_concurrent": {}})).json()
    assert p["model_max_concurrent"] == {}
    bad = await hq.http.put(f"/api/providers/{p['id']}", json={**base, "model_max_concurrent": {"qwen4": -1}})
    assert bad.status_code == 422


async def test_each_model_has_its_own_context_window_on_the_provider(hq):
    """Basalt runs qwen4 at 65,536; an agent on it with a blank window uses that, and a
    refusal that states a smaller limit is saved there for every worker and restart."""
    from types import SimpleNamespace

    from app import context

    p = (await hq.http.post("/api/providers", json={
        "name": "Basalt", "kind": "openai_compatible", "base_url": "http://einstein:8000/v1",
        "model_context_windows": {"qwen4": 65536, "inkling": 131072, "dropped": 0}})).json()
    assert p["model_context_windows"] == {"qwen4": 65536, "inkling": 131072}
    base = {"name": "Basalt", "kind": "openai_compatible", "base_url": "http://einstein:8000/v1"}
    assert (await hq.http.put(f"/api/providers/{p['id']}", json=base)).json()["model_context_windows"]["qwen4"] == 65536
    bad = await hq.http.put(f"/api/providers/{p['id']}", json={**base, "model_context_windows": {"qwen4": 500}})
    assert bad.status_code == 422

    def on(model, window=None):
        return SimpleNamespace(context_window=window, provider_id=p["id"], model=model,
                               fallback_provider_id=None, fallback_model=None)

    window, source = await context.window_for(on("qwen4"))
    assert window == 65536 and "qwen4" in source and "Basalt" in source
    assert (await context.window_for(on("inkling")))[0] == 131072
    assert (await context.window_for(on("qwen4", window=32768)))[0] == 32768  # the agent's own wins

    context._learned.clear()
    assert context.remember_window(p["id"], "gemma", 49152) == "Basalt"
    context._learned.clear()  # a restarted worker: only the database knows
    assert (await context.window_for(on("gemma")))[0] == 49152
    got = (await hq.http.get("/api/providers")).json()
    assert next(x for x in got if x["id"] == p["id"])["model_context_windows"]["gemma"] == 49152


async def test_the_running_model_is_held_to_its_own_limit(hq):
    """Qwen4 takes over from Gemma, then runs one request at a time."""
    slots.use(hq.broker.r)
    limits = {"gemma": 2, "qwen4": 1}
    active: dict[str, int] = {"gemma": 0, "qwen4": 0}
    peak = {"gemma": 0, "qwen4": 0}

    async def job(model: str, delay: float = 0.0):
        await asyncio.sleep(delay)
        async with slots.slot("basalt5", limits[model], model=model):
            active[model] += 1
            peak[model] = max(peak[model], active[model])
            await asyncio.sleep(0.3)
            active[model] -= 1

    await asyncio.gather(*(job("gemma") for _ in range(3)), *(job("qwen4", 0.1) for _ in range(2)))
    assert peak == {"gemma": 2, "qwen4": 1}


async def test_side_by_side_models_keep_to_their_own_limits(hq):
    """No one-model rule: Qwen4 at 1 at once, while others share the provider's 3."""
    slots.use(hq.broker.r)
    active: dict[str, int] = {"qwen4": 0, "total": 0}
    peak = {"qwen4": 0, "total": 0}

    async def job(model: str):
        own = 1 if model == "qwen4" else 0
        async with slots.slot("vllm", 3, per_model=(model, own)):
            active["total"] += 1
            if model == "qwen4":
                active["qwen4"] += 1
            peak["qwen4"] = max(peak["qwen4"], active["qwen4"])
            peak["total"] = max(peak["total"], active["total"])
            await asyncio.sleep(0.3)
            active["total"] -= 1
            if model == "qwen4":
                active["qwen4"] -= 1

    await asyncio.gather(*(job("qwen4") for _ in range(3)), *(job("gemma") for _ in range(3)))
    assert peak == {"qwen4": 1, "total": 3}
    assert await slots.in_use("vllm") == 0 and await slots.in_use("vllm", "qwen4") == 0
