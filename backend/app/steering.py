"""Messages you send an agent while it's working on a request.

This module is the default, which waits. "Send now" is app/interrupt.py, on top of it.

Without this, a message sent mid-request was a new turn that waited for the conversation
lock, so the agent only saw it once the whole request was finished. Now it goes to the turn
that's running, and the agent takes it into account at its next action:

* **working through next actions** (app/nextactions.py): between steps. The step in progress
  finishes, then the remaining steps are kept, replaced or stopped in the light of it
  (Runtime._weigh_messages), and every later step and the reply are given it;
* **one run** (a request that wasn't planned, or the reply after the last step): with the
  next model request, after the tool call in progress (Runtime.build_agent).

A message can go to a delegated task the same way (Runtime.steer_job: Steer on a delegation
card, a sub-agent's card or a goal team's action, or a reply to a notice about it). Whoever
handed out the task is told what you said with its result (told). If the task ends before the
message is read, the agent leading the conversation gets it.

A row per message (SteeringMessage) is the source of truth, so a message survives a worker
restart. Its status only ever moves from "waiting", once, with a conditional update, so
whoever gets there first decides what happens to it:

  waiting -> picked_up   the running turn took it
          -> queued      the turn ended first: it became a turn of its own, as before (a
                         task: passed on to the agent leading the conversation)
          -> stopped     you pressed Stop before it was picked up

The sender adds the row and then looks at the job again; the worker finishes the job and then
looks for rows. Whichever order those land in, one of the two sees the other's, so a message
can't fall in between. The message in the chat carries the same state in its meta ("steer").
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import func
from sqlalchemy import update as sa_update
from sqlmodel import col, select

from . import db
from .models import Job, JobKind, JobStatus, SteeringMessage

WAITING, PICKED_UP, QUEUED, STOPPED = "waiting", "picked_up", "queued", "stopped"

NOW_NOTE = ("[The user interrupted you with this message. What you were doing was cut off there. "
            "Work out what it means for the request and for what you've done so far: where it differs "
            "from either, it wins. Then carry on from here, keeping what still fits.]")
NOTE = ("[The user sent this while you were working on their request. Take it into account from "
        "here on: where it differs from the request or from what you planned, it wins. Keep what "
        "you've already done that still fits.]")


def running_turn(thread_id: str, agent_id: str) -> Job | None:
    """The turn this agent is working on in this conversation. The oldest, when another has
    been picked up and waits behind it for the conversation."""
    with db.session() as s:
        return s.exec(select(Job).where(
            Job.origin_thread_id == thread_id, Job.assignee_agent_id == agent_id,
            Job.kind == JobKind.turn, Job.status == JobStatus.running)
            .order_by(col(Job.created_at))).first()


def add(job: Job, *, message_id: str, text: str, meta: dict[str, Any], now: bool = False) -> SteeringMessage:
    row = SteeringMessage(job_id=job.id, thread_id=job.origin_thread_id, agent_id=job.assignee_agent_id,
                          message_id=message_id, text=text, meta=meta, now=now,
                          now_at=datetime.now(timezone.utc) if now else None)
    with db.session() as s:
        s.add(row)
        s.commit()
        s.refresh(row)
    return row


def move(row_id: str, to: str, *, step: int | None = None) -> bool:
    """Take a waiting message out of waiting. False: something else already did."""
    with db.session() as s:
        done = s.exec(sa_update(SteeringMessage)
                      .where(col(SteeringMessage.id) == row_id, col(SteeringMessage.status) == WAITING)
                      .values(status=to, step=step, settled_at=datetime.now(timezone.utc)))
        s.commit()
        return done.rowcount == 1


def _rows(job_id: str, status: str) -> list[SteeringMessage]:
    with db.session() as s:
        return list(s.exec(select(SteeringMessage).where(
            SteeringMessage.job_id == job_id, SteeringMessage.status == status)
            .order_by(col(SteeringMessage.created_at))).all())


def settle(job_id: str, to: str, *, step: int | None = None) -> list[SteeringMessage]:
    """Move every waiting message of a job to `to`; returns the ones this call moved."""
    return [r for r in _rows(job_id, WAITING) if move(r.id, to, step=step)]


def waiting(job_id: str, *, now: bool = False) -> bool:
    """Whether a job has a message it hasn't picked up (`now`: one sent with Send now)."""
    return any(r.now or not now for r in _rows(job_id, WAITING))


def hurry(message_id: str) -> SteeringMessage | None:
    """Send now for a message that's already waiting. None: it isn't waiting any more."""
    with db.session() as s:
        done = s.exec(sa_update(SteeringMessage)
                      .where(col(SteeringMessage.message_id) == message_id, col(SteeringMessage.status) == WAITING)
                      .values(now=True, now_at=func.coalesce(SteeringMessage.now_at,
                                                                    datetime.now(timezone.utc))))
        s.commit()
        if done.rowcount != 1:
            return None
        return s.exec(select(SteeringMessage).where(SteeringMessage.message_id == message_id)).first()


def left_behind() -> list[str]:
    """Finished jobs that still have a waiting message: their worker died before passing it
    on, or was from before this existed (it was finishing up during an upgrade)."""
    with db.session() as s:
        return list(s.exec(select(SteeringMessage.job_id).join(
            Job, col(Job.id) == col(SteeringMessage.job_id)).where(
            SteeringMessage.status == WAITING,
            col(Job.status).in_([JobStatus.done, JobStatus.failed])).distinct()).all())


def picked_up(job_id: str) -> list[SteeringMessage]:
    """The messages a job has taken, oldest first: a turn that starts again after its worker
    died needs them, since the run that took them is gone."""
    return _rows(job_id, PICKED_UP)


def told(job_id: str, name: str) -> str:
    """For whoever handed out a task: what you told its agent directly while it worked ("" if
    nothing), so the result isn't taken for something that went wrong, or undone."""
    said = [str((r.meta or {}).get("said") or r.text).strip() for r in picked_up(job_id)]
    if not said:
        return ""
    return (f"While {name} worked on this, the user wrote to them directly: "
            + " / ".join(f"“{x[:1000]}”" for x in said)
            + " The result takes that into account, so it may differ from what you asked for. Treat it "
              "as the user's wish for your own work too.")


def entry(row: SteeringMessage) -> dict[str, Any]:
    """A message as it's kept with a run or on a plan."""
    from . import huddles

    note = huddles.reply_note((row.meta or {}).get("reply_to"), row.agent_id)
    return {"id": row.id, "text": f"{note}\n{row.text}" if note else row.text, "attachments": list((row.meta or {}).get("attachments") or [])}


def note(messages: list[dict], *, interrupted: bool = False) -> str:
    """The messages as a prompt for the agent."""
    return (NOW_NOTE if interrupted else NOTE) + "\n" + "\n\n".join(m["text"].strip() for m in messages)
