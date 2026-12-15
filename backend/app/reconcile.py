"""Puts back jobs the queue lost (runs in the API process).

A job lives in two places: its row in Postgres, the source of truth, and an entry in its
pool's Valkey stream, which is what workers read. Normally they agree: the entry is added
right after the row and deleted when the worker acknowledges the finished job. They can come
apart when the API dies between writing the row and adding the entry, or when Valkey loses
its last second of writes (appendfsync everysec) or its whole volume. A job left like that
stays queued or running for ever: its schedule skips every later run ("the previous run is
still going"), its goal waits, and its agent can't be deleted.

Every AHQ_RECONCILE_INTERVAL seconds this looks at jobs queued or running for longer than
AHQ_RECONCILE_AFTER seconds:
* queued, with no stream entry: put back on its pool's stream;
* running, with no stream entry, on a worker that's gone (no heartbeat): put back too. The
  worker that picks it up counts it as another attempt, and after AHQ_MAX_ATTEMPTS it's given
  up and reported as failed, the same as a job whose worker keeps dying;
* queued, with its entry, in a pool no live worker serves: logged (once an hour per pool),
  since nothing will run it until a worker for that pool starts.

The same loop also passes on messages you sent an agent mid-request whose turn ended without
picking them up or handing them on (app/steering.py): each gets a turn of its own.

Putting a job back is safe even if it turns out to be finished after all: a worker skips a
job that is already done or failed.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlmodel import col, select

from . import db
from .broker import Broker
from .config import settings
from .models import Job, JobStatus

log = logging.getLogger("agent_hq.reconcile")


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def reconcile(broker: Broker, *, after: float | None = None) -> dict[str, Any]:
    """One pass. Returns {"requeued": [job ids], "waiting": {pool: count}}."""
    after = settings.reconcile_after if after is None else after
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=after)
    with db.session() as s:
        jobs = list(s.exec(select(Job).where(col(Job.status).in_([JobStatus.queued, JobStatus.running]))).all())
    stale = [j for j in jobs
             if (_aware(j.started_at if j.status == JobStatus.running and j.started_at else j.created_at)
                 or cutoff) < cutoff]
    report: dict[str, Any] = {"requeued": [], "waiting": {}}
    if not stale:
        return report
    in_stream: dict[str, set[str]] = {}
    for pool in {j.pool for j in stale}:
        in_stream[pool] = await broker.stream_job_ids(pool)
    served = {p for w in await broker.workers() for p in w.get("pools", [])}
    for j in stale:
        if j.id in in_stream[j.pool]:
            if j.status == JobStatus.queued and j.pool not in served:
                report["waiting"][j.pool] = report["waiting"].get(j.pool, 0) + 1
            continue  # a worker has it, or will (reclaim covers a dead worker's entries)
        if j.status == JobStatus.running and j.worker and await broker.worker_alive(j.worker):
            continue  # still being worked on; its worker acknowledges it when done
        await broker.enqueue(j.pool, j.id)
        report["requeued"].append(j.id)
        log.warning("job %s was %s with nothing in the %s queue%s; put it back", j.id, j.status.value,
                    j.pool, f" and its worker {j.worker} gone" if j.status == JobStatus.running else "")
    for pool, n in report["waiting"].items():
        if await broker.try_cooldown(f"reconcile:waiting:{pool}", 3600):
            log.warning("%d job(s) waiting in pool %s, which no running worker serves", n, pool)
    return report


async def loop(broker: Broker, rt: Any = None) -> None:
    while True:
        await asyncio.sleep(settings.reconcile_interval)
        try:
            await reconcile(broker)
        except Exception:
            log.exception("job reconcile failed")
        if rt is not None:
            try:
                await rt.release_left_messages()
            except Exception:
                log.exception("passing on messages left by finished turns failed")
