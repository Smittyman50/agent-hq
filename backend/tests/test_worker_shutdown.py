"""Stopping a worker (a deploy, a restart) drains it instead of crashing it (app/worker.py).

The worker stops taking jobs, lets the ones it's running finish and acknowledges them, so a
deploy doesn't rerun them. A job still running at the deadline is handed back unacknowledged,
and a live worker reclaims it.
"""

from __future__ import annotations

import asyncio
import uuid

from app.broker import Broker
from app.worker import Worker


class FakeRuntime:
    """Just enough of Runtime for Worker: a broker, and execute() that we control."""

    def __init__(self, broker: Broker, block: asyncio.Event | None = None) -> None:
        self.broker = broker
        self.block = block
        self.started: list[str] = []
        self.finished: list[str] = []
        self.cancelled: list[str] = []

    async def execute(self, job_id: str, worker: str) -> None:
        self.started.append(job_id)
        try:
            if self.block is not None:
                await self.block.wait()
        except asyncio.CancelledError:
            self.cancelled.append(job_id)
            raise
        self.finished.append(job_id)


def _pool() -> str:
    """A queue of its own: the test Valkey is shared by the whole suite, so the shared
    "default" queue can hold other tests' leftovers, which these workers would reclaim."""
    return f"shutdown-{uuid.uuid4().hex[:8]}"


async def _until(cond, timeout: float = 5.0) -> None:
    for _ in range(int(timeout * 50)):
        if cond():
            return
        await asyncio.sleep(0.02)
    raise AssertionError("condition not met in time")


async def test_stopping_finishes_running_jobs_and_takes_no_new_ones(redis_url):
    broker = Broker(redis_url)
    release = asyncio.Event()
    rt = FakeRuntime(broker, release)
    pool = _pool()
    # claim_idle_ms=400: reads block 0.2 s, so the read in progress when it stops ends quickly.
    w = Worker(rt, name="w-drain", pools=[pool], concurrency=2, claim_idle_ms=400, heartbeat=0.1)
    await broker.enqueue(pool, "job-a")
    await w.start()
    await _until(lambda: rt.started == ["job-a"])

    stopping = asyncio.create_task(w.stop())  # what SIGTERM does, with no deadline
    await asyncio.sleep(0.6)  # its last read has ended
    await broker.enqueue(pool, "job-b")  # arrives while it drains
    await asyncio.sleep(0.5)
    assert rt.started == ["job-a"] and not stopping.done()  # no new work, still finishing
    [me] = [x for x in await broker.workers() if x["name"] == "w-drain"]
    assert me["draining"] is True and me["busy"] == 1  # the registry shows it draining

    release.set()
    await asyncio.wait_for(stopping, 5)
    assert rt.finished == ["job-a"] and not rt.cancelled
    assert await broker.pending_count(pool) == 0  # job-a acknowledged; job-b never taken
    assert not [x for x in await broker.workers() if x["name"] == "w-drain"]

    # job-b waited in the stream for the next worker.
    rt2 = FakeRuntime(broker)
    w2 = Worker(rt2, name="w-next", pools=[pool], concurrency=1, claim_idle_ms=600000, heartbeat=0.1)
    await w2.start()
    await _until(lambda: rt2.finished == ["job-b"])
    await w2.stop()
    await broker.close()


async def test_a_job_still_running_at_the_deadline_is_handed_back(redis_url):
    broker = Broker(redis_url)
    rt = FakeRuntime(broker, asyncio.Event())  # never finishes
    pool = _pool()
    w = Worker(rt, name="w-slow", pools=[pool], concurrency=1, claim_idle_ms=300, heartbeat=0.1)
    await broker.enqueue(pool, "job-long")
    await w.start()
    await _until(lambda: rt.started == ["job-long"])

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    await asyncio.wait_for(w.stop(deadline=0.5), 5)
    assert 0.4 <= loop.time() - t0 < 3  # waited for the deadline, then gave up
    assert rt.cancelled == ["job-long"] and not rt.finished
    assert await broker.pending_count(pool) == 1  # unacknowledged: handed back

    # A live worker reclaims it once it idles past AHQ_CLAIM_IDLE_MS, and runs it.
    rt2 = FakeRuntime(broker)
    w2 = Worker(rt2, name="w-live", pools=[pool], concurrency=1, claim_idle_ms=300, heartbeat=0.1)
    await w2.start()
    await _until(lambda: rt2.finished == ["job-long"])
    await w2.stop()
    assert await broker.pending_count(pool) == 0
    await broker.close()


async def test_the_registry_survives_a_valkey_blip(redis_url, monkeypatch):
    broker = Broker(redis_url)
    rt = FakeRuntime(broker)
    w = Worker(rt, name="w-blip", pools=[_pool()], concurrency=1, claim_idle_ms=600000, heartbeat=0.1)
    real = broker.heartbeat_worker
    calls = {"n": 0}

    async def flaky(name, info, ttl):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionError("valkey went away for a moment")
        await real(name, info, ttl)

    monkeypatch.setattr(broker, "heartbeat_worker", flaky)
    await w.start()
    await _until(lambda: calls["n"] >= 4)  # kept going past the failed heartbeat
    assert [x for x in await broker.workers() if x["name"] == "w-blip"]
    await w.stop()
    await broker.close()


async def test_a_worker_never_reclaims_a_job_it_is_running(redis_url):
    """A late heartbeat lets a running job's entry idle past AHQ_CLAIM_IDLE_MS. The worker's
    own reclaim check then claims it, and must not start the same job a second time."""
    broker = Broker(redis_url)
    release = asyncio.Event()
    rt = FakeRuntime(broker, release)
    pool = _pool()
    # A heartbeat far longer than claim_idle_ms: the entry goes idle while the job runs.
    w = Worker(rt, name="w-self", pools=[pool], concurrency=4, claim_idle_ms=200, heartbeat=5)
    await broker.enqueue(pool, "job-once")
    await w.start()
    await _until(lambda: rt.started == ["job-once"])
    await asyncio.sleep(1.0)  # several reclaim checks with the entry idle
    assert rt.started == ["job-once"]  # still running once
    release.set()
    await _until(lambda: rt.finished == ["job-once"])
    await w.stop()
    assert await broker.pending_count(pool) == 0
    await broker.close()
