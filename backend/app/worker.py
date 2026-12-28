"""Worker process: pulls jobs from Valkey streams and runs agents.

Run as many as you like, on any machines that can reach Postgres and Valkey:

    python -m app.worker --pools default --concurrency 4
    python -m app.worker --pools desktop --name docker1-desktop

Reliability:
* A job is acknowledged only after it finishes. While it runs, the worker refreshes
  the entry every AHQ_WORKER_HEARTBEAT seconds.
* If a worker dies, its entries go idle; any live worker on that pool reclaims them
  after AHQ_CLAIM_IDLE_MS and runs them again (up to AHQ_MAX_ATTEMPTS times).
* Stopping (SIGTERM, e.g. a deploy) drains: the worker stops taking new jobs, lets the ones
  it is running finish, and after AHQ_WORKER_STOP_DEADLINE seconds hands back whatever is
  still running, unacknowledged, for a live worker to reclaim. Keep that deadline under the
  container's stop_grace_period (docker-compose.yml), or Docker kills it mid-job first.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal

from . import db, live_settings
from .broker import Broker
from .config import settings
from .runtime import Runtime, open_checkpointer, slot_var
from .telemetry import setup_telemetry
from .warm import warm

log = logging.getLogger("agent_hq.worker")


class Worker:
    def __init__(self, runtime: Runtime, *, name: str, pools: list[str], concurrency: int,
                 claim_idle_ms: int | None = None, heartbeat: float | None = None) -> None:
        self.rt = runtime
        self.broker = runtime.broker
        self.name = name
        self.pools = pools
        self.concurrency = concurrency
        self.claim_idle_ms = claim_idle_ms or settings.claim_idle_ms
        self.heartbeat = heartbeat or settings.worker_heartbeat
        self.sem = asyncio.Semaphore(concurrency)
        self._loops: list[asyncio.Task] = []
        self._jobs: set[asyncio.Task] = set()
        self._entries: set[str] = set()  # stream entries this worker is running right now
        # How long one stream read blocks: short enough to check for stale entries on time.
        self._every = max(self.claim_idle_ms / 2000, 0.1)
        self._block_ms = int(min(2000, self._every * 1000))
        self._running = False   # taking new jobs
        self._draining = False  # stopping: finishing the jobs it has, taking no more

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        for p in self.pools:
            await self.broker.ensure_group(p)
        self._running = True
        self._reader = asyncio.create_task(self._read_loop())
        self._registry = asyncio.create_task(self._registry_loop())
        self._loops = [self._reader, self._registry]
        log.info("worker %s started: pools=%s concurrency=%s", self.name, self.pools, self.concurrency)

    async def stop(self, *, graceful: bool = True, deadline: float | None = None) -> None:
        """Stop taking jobs, then wait for the running ones to finish: at most `deadline`
        seconds (None = as long as they take). Jobs still running then are cancelled and left
        unacknowledged, so a live worker reclaims them. graceful=False abandons in-flight jobs
        at once without acking (simulates a crash)."""
        self._running = False
        self._draining = True
        # Let the read in progress finish rather than cancel it: cancelling doesn't cancel it in
        # Valkey, so a job arriving meanwhile would be delivered to this worker and never run.
        # A job it does deliver is run with the rest. (It may be waiting for a free slot instead;
        # then it holds nothing and is safe to cancel.)
        if graceful:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(self._reader), self._block_ms / 1000 + 1)
        self._reader.cancel()  # no new or reclaimed jobs from here on; the registry keeps reporting busy
        if graceful and self._jobs:
            log.info("worker %s finishing %d running job(s)%s", self.name, len(self._jobs),
                     f" (up to {deadline:g}s)" if deadline is not None else "")
            _, left = await asyncio.wait(set(self._jobs), timeout=deadline)
            if left:
                log.warning("worker %s handing back %d job(s) still running after %gs; a live "
                            "worker will reclaim them", self.name, len(left), deadline)
        for t in self._jobs:
            t.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)
        self._draining = False
        self._registry.cancel()
        await asyncio.gather(*self._loops, return_exceptions=True)
        with contextlib.suppress(Exception):
            await self.broker.remove_worker(self.name)

    # ------------------------------------------------------------ loops

    async def _read_loop(self) -> None:
        """Take one job per free slot: first any stale entry a dead (or stopped) worker left
        unacknowledged, checked every half AHQ_CLAIM_IDLE_MS, else the next new one. Reclaiming
        here rather than in a loop of its own means a worker with one slot reclaims too: the
        slot is never held by a blocked read when it's time to check."""
        loop = asyncio.get_running_loop()
        every, block_ms = self._every, self._block_ms
        next_reclaim = 0.0
        while self._running:
            await self.sem.acquire()
            if not self._running:  # stopped while it waited for a slot: take nothing more
                self.sem.release()
                return
            try:
                if loop.time() >= next_reclaim:
                    next_reclaim = loop.time() + every
                    claimed = await self._claim_stale()
                    if claimed and claimed[1] in self._entries:
                        # Its heartbeat was late, but this worker is running it already: claiming
                        # it again just reset its idle time. Running it twice would repeat its work.
                        claimed = None
                    if claimed:
                        log.warning("reclaimed job %s from a dead worker", claimed[2])
                        self._spawn(*claimed)
                        next_reclaim = 0.0  # there may be more: look again at the next free slot
                        continue
                entries = await self.broker.read(self.pools, self.name, block_ms=block_ms)
            except asyncio.CancelledError:
                self.sem.release()
                raise
            except Exception:
                self.sem.release()
                log.exception("stream read failed; retrying")
                await asyncio.sleep(2)
                continue
            if not entries:
                self.sem.release()
                continue
            self._spawn(*entries[0])

    async def _claim_stale(self) -> tuple[str, str, str] | None:
        for pool in self.pools:
            try:
                claimed = await self.broker.claim_stale(pool, self.name, self.claim_idle_ms)
            except Exception:
                log.exception("reclaim failed")
                continue
            if claimed:
                return claimed[0]
        return None

    async def _registry_loop(self) -> None:
        while self._running or self._draining:
            try:
                await self.broker.heartbeat_worker(self.name, {
                    "name": self.name, "pools": self.pools, "concurrency": self.concurrency,
                    "busy": len(self._jobs), "draining": self._draining}, ttl=int(self.heartbeat * 3) + 1)
            except Exception:  # a Valkey blip mustn't drop the worker from the registry for good
                log.exception("worker registry heartbeat failed; retrying")
            await asyncio.sleep(self.heartbeat)

    # ------------------------------------------------------------ jobs

    def _spawn(self, pool: str, entry_id: str, job_id: str) -> None:
        task = asyncio.create_task(self._handle(pool, entry_id, job_id))
        self._jobs.add(task)
        self._entries.add(entry_id)
        task.add_done_callback(self._jobs.discard)
        task.add_done_callback(lambda _t: self._entries.discard(entry_id))

    async def _handle(self, pool: str, entry_id: str, job_id: str) -> None:
        slot_var.set(self.sem)
        toucher = asyncio.create_task(self._touch(pool, entry_id))
        try:
            await self.rt.execute(job_id, worker=self.name)
            await self.broker.ack(pool, entry_id)
        except asyncio.CancelledError:
            raise  # crash/shutdown: leave unacked so another worker reclaims it
        except Exception:
            # Infrastructure failure (DB/Valkey). Leave unacked; it will be retried.
            log.exception("job %s errored outside the agent; leaving for retry", job_id)
        finally:
            toucher.cancel()
            self.sem.release()

    async def _touch(self, pool: str, entry_id: str) -> None:
        while True:
            await asyncio.sleep(self.heartbeat)
            with contextlib.suppress(Exception):
                await self.broker.touch(pool, self.name, entry_id)


async def run_worker(name: str, pools: list[str], concurrency: int) -> None:
    setup_telemetry(service_suffix="worker")
    db.init_db()
    live_settings.refresh()  # what you set on Settings → System
    limits = asyncio.create_task(live_settings.loop())
    broker = Broker(settings.redis_url)
    async with open_checkpointer() as saver:
        worker = Worker(Runtime(broker, saver), name=name, pools=pools, concurrency=concurrency)
        await worker.start()
        warming = asyncio.create_task(warm())
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):  # Windows
                loop.add_signal_handler(sig, stop.set)
        try:
            await stop.wait()
        finally:
            log.info("shutting down; finishing in-flight jobs")
            await worker.stop(graceful=True, deadline=settings.worker_stop_deadline)
            limits.cancel()
            warming.cancel()
            await broker.close()


def main() -> None:
    p = argparse.ArgumentParser(description="Agent HQ worker")
    p.add_argument("--name", default=settings.worker_name)
    p.add_argument("--pools", default=",".join(settings.worker_pools),
                   help="comma-separated worker pools to serve")
    p.add_argument("--concurrency", type=int, default=settings.worker_concurrency)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO)
    pools = [x.strip() for x in a.pools.split(",") if x.strip()]
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_worker(a.name, pools, a.concurrency))


if __name__ == "__main__":
    main()
