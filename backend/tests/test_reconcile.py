"""Jobs the queue lost are put back (app/reconcile.py).

A job whose stream entry is gone (the API died between writing the row and adding the entry,
or Valkey lost its last writes) would otherwise stay queued or running for ever, blocking its
schedule, its goal and deleting its agent.
"""

from __future__ import annotations

from app import db, reconcile
from app.models import Job, JobStatus
from app.runtime import update_job


async def _lose_entry(hq, job: Job) -> None:
    """What a crash mid-enqueue or Valkey losing writes leaves: the row, no stream entry."""
    r = hq.runtime.broker.r
    for entry_id, fields in await r.xrange(f"ahq:jobs:{job.pool}"):
        if fields.get("job_id") == job.id:
            await r.xdel(f"ahq:jobs:{job.pool}", entry_id)


async def test_a_lost_queued_job_is_put_back_and_runs(hq):
    a = await hq.agent(name="Duke", model="fake:echo")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "status check")  # queued, no worker running yet
    [job] = hq.jobs()
    broker = hq.runtime.broker
    assert job.id in await broker.stream_job_ids(job.pool)
    await _lose_entry(hq, job)
    assert job.id not in await broker.stream_job_ids(job.pool)

    # Too young to count as lost: left alone (it may be a moment from being enqueued).
    assert (await reconcile.reconcile(broker, after=300))["requeued"] == []
    report = await reconcile.reconcile(broker, after=0)
    assert report["requeued"] == [job.id]
    assert job.id in await broker.stream_job_ids(job.pool)
    assert (await reconcile.reconcile(broker, after=0))["requeued"] == []  # in the queue now: once

    await hq.start_worker()
    assert len(await hq.wait_agent_replies(t["id"], 1)) == 1
    assert hq.jobs()[-1].status == JobStatus.done


async def test_a_running_job_is_put_back_only_when_its_worker_is_gone(hq):
    a = await hq.agent(name="Duke", model="fake:echo")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "status check")
    [job] = hq.jobs()
    broker = hq.runtime.broker
    await _lose_entry(hq, job)
    update_job(job.id, status=JobStatus.running, worker="worker-gone", attempts=1)

    # Its worker is alive: it is still being worked on, so it's left alone.
    await broker.heartbeat_worker("worker-gone", {"name": "worker-gone", "pools": ["default"]}, ttl=60)
    assert (await reconcile.reconcile(broker, after=0))["requeued"] == []

    # The worker is gone and so is the entry: back on the queue, as another attempt.
    await broker.remove_worker("worker-gone")
    assert (await reconcile.reconcile(broker, after=0))["requeued"] == [job.id]
    await hq.start_worker()
    assert len(await hq.wait_agent_replies(t["id"], 1)) == 1
    done = hq.jobs()[-1]
    assert done.status == JobStatus.done and done.attempts == 2


async def test_jobs_still_in_the_queue_are_left_alone(hq):
    a = await hq.agent(name="Duke", model="fake:echo", pool="gpu")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "status check")
    [job] = hq.jobs()
    assert job.pool == "gpu"
    report = await reconcile.reconcile(hq.runtime.broker, after=0)
    assert report == {"requeued": [], "waiting": {"gpu": 1}}  # nobody serves gpu: noted, not touched
    with db.session() as s:
        assert s.get(Job, job.id).status == JobStatus.queued
