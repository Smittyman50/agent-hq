"""A turn that loses its conversation lock stops (audit B1).

Why: the lock that keeps one turn at a time per conversation lives 60 s and is renewed every
20 s. A failed renewal used to be ignored and the turn ran on; if the lock had expired (a
long stall, Valkey down for a minute), the next turn for the same conversation could take it
and both wrote the same history, giving two replies and a forked checkpoint. Now a turn whose
lock expired is cancelled and saves nothing, unless another worker reclaimed the same job, in
which case it quietly leaves the job to that run."""

from __future__ import annotations

import asyncio

import pytest
from pydantic_ai import ModelResponse, TextPart
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import LockNotOwnedError

from app.models import JobStatus, Role
from app.runtime import LOST_LOCK_MESSAGE, Runtime, update_job

from .conftest import SCRIPTS

GATE: dict[str, asyncio.Event] = {}


async def holder(messages, info):
    """Waits at the gate, then answers."""
    GATE["reached"].set()
    await GATE["open"].wait()
    return ModelResponse(parts=[TextPart("Late answer")])


SCRIPTS["holder"] = holder


@pytest.fixture
def quick_lock(monkeypatch):
    # Short enough to test in seconds, long enough that a slow run (SQLite calls block the
    # event loop) doesn't let the lock lapse on its own before the turn reaches the model.
    monkeypatch.setattr(Runtime, "LOCK_TTL", 6)
    monkeypatch.setattr(Runtime, "LOCK_RENEW", 0.2)


async def _until(cond, timeout=10.0):
    for _ in range(int(timeout / 0.05)):
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


async def _start_held_turn(hq):
    GATE.update(reached=asyncio.Event(), open=asyncio.Event())
    await hq.start_worker()
    a = await hq.agent(name="Holder", model="fake:holder")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "take your time")
    await asyncio.wait_for(GATE["reached"].wait(), 10)
    job = next(j for j in hq.jobs() if j.origin_thread_id == t["id"])
    keys = [k async for k in hq.broker.r.scan_iter("ahq:lock:thread:*")]
    assert keys == [f"ahq:lock:thread:{t['id']}".encode()] or keys == [f"ahq:lock:thread:{t['id']}"]
    return t, job, keys[0]


def _job(hq, job_id):
    return next(j for j in hq.jobs() if j.id == job_id)


async def test_a_turn_that_loses_its_lock_stops_and_saves_nothing(hq, quick_lock):
    t, job, key = await _start_held_turn(hq)
    # The lock lapses and another turn takes it.
    await hq.broker.r.set(key, "another-turn", px=60_000)

    await _until(lambda: _job(hq, job.id).status == JobStatus.failed)
    GATE["open"].set()  # the model would answer now, but the turn is gone
    await asyncio.sleep(0.5)
    msgs = hq.messages(t["id"])
    assert not [m for m in msgs if m.role == Role.agent]
    assert any(m.role == Role.event and LOST_LOCK_MESSAGE in m.content for m in msgs)
    assert _job(hq, job.id).error == LOST_LOCK_MESSAGE
    # It didn't release the other turn's lock on its way out.
    assert await hq.broker.r.get(key) in (b"another-turn", "another-turn")


async def test_a_reclaimed_job_is_left_to_the_worker_running_it_now(hq, quick_lock):
    t, job, key = await _start_held_turn(hq)
    # This worker stalled: another one reclaimed the job (a new attempt) and holds the lock.
    update_job(job.id, attempts=job.attempts + 1, worker="w2")
    await hq.broker.r.set(key, "w2-turn", px=60_000)

    await asyncio.sleep(1.5)  # several renewals: the loss is noticed and the turn stops
    GATE["open"].set()
    await asyncio.sleep(0.5)
    now = _job(hq, job.id)
    assert now.status == JobStatus.running and now.worker == "w2"  # untouched: w2's to finish
    msgs = hq.messages(t["id"])
    assert not [m for m in msgs if m.role == Role.agent]
    assert not [m for m in msgs if m.role == Role.event and "Error" in (m.content or "")]


async def test_a_turn_that_keeps_its_lock_finishes(hq, quick_lock):
    t, job, key = await _start_held_turn(hq)
    await asyncio.sleep(7)  # longer than the lock's life: renewals keep it
    assert await hq.broker.r.get(key) is not None
    GATE["open"].set()
    assert (await hq.wait_agent_replies(t["id"], 1))[0] == "Late answer"
    assert _job(hq, job.id).status == JobStatus.done


async def test_renewal_retries_a_valkey_error_and_gives_up_only_when_the_lock_is_gone(monkeypatch):
    monkeypatch.setattr(Runtime, "LOCK_RENEW", 0.01)
    calls = []

    class Lock:
        async def extend(self, ttl, replace_ttl=False):
            calls.append(ttl)
            if len(calls) == 1:
                raise RedisConnectionError("Valkey blip")
            if len(calls) == 3:
                raise LockNotOwnedError("expired")

    lost = asyncio.Event()
    await asyncio.wait_for(Runtime._keep_lock(Lock(), lost, "k"), 5)
    assert len(calls) == 3 and lost.is_set()
