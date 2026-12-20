"""Send now: cut off what an agent is doing so it reads your message straight away.

A message you send while an agent works is picked up at its next action (app/steering.py).
Sent with "Send now", it doesn't wait for that. The turn's Watcher (one per running turn)
sees it within AHQ_STOP_POLL seconds and cuts every model run the turn has going, each a
CuttableRun, and nothing else: the turn itself, its plan and the work it delegated go on.

A cut run ends with Interrupted, which carries its transcript, closed so it can be carried on
from: results of the tool calls that finished are in it, and the calls that were cut off say
so. Runtime decides what happens next: a request worked in one run carries on with your
message added; a next action is weighed against the plan first (Runtime._weigh_messages).

What isn't cut off: a tool call that changes something outside Agent HQ, unless its tool says
it's safe. The cut waits until it returns (CuttableRun.hold). Cut straight away are model
requests, calls to read-only tools, waiting (on a delegate, an approval, you), and tools whose
metadata has "agent_hq/interrupt": "ok", such as running code on a workbench.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from contextvars import ContextVar
from typing import Any

from pydantic_ai.messages import (ModelMessage, ModelRequest, ModelResponse, ToolCallPart, ToolReturnPart,
                                  UserPromptPart)

from . import steering
from .config import settings

log = logging.getLogger("agent_hq.interrupt")

META_KEY = "agent_hq/interrupt"  # on a tool: "ok" = a call to it may be cut off
# Agent HQ's own tools that wait or only look. Its other tools are quick, and finish.
CUTTABLE_TOOLS = {"delegate", "spawn_subagent", "wait_for_job", "ask_user_to_take_over",
                  "run_with_tools", "look", "locate", "look_at_attachment", "look_at_file",
                  "watch_video"}

CUT_OFF = ("Cut off: the user interrupted you before this returned. It may or may not have taken "
           "effect, so check before you do it again.")

# The run the current code belongs to; tool calls inherit it.
current: ContextVar["CuttableRun | None"] = ContextVar("ahq_cuttable_run", default=None)


class Interrupted(BaseException):
    """A run was cut off by Send now. A BaseException, like CancelledError, so nothing that
    handles a failing model or tool takes it for one."""

    def __init__(self, messages: list[ModelMessage], calls: list[str], left: list[str] | None = None) -> None:
        super().__init__("interrupted by a message from the user")
        self.messages = messages  # the run so far, every tool call in it answered
        self.calls = calls        # the tool calls that were cut off
        self.left = left or []    # work that goes on without it (CuttableRun.left)


class CuttableRun:
    """One model run that Send now may cut off."""

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.cut = False
        self.holding = 0
        # What to tell the model about a call that was cut off, by tool call ID, when there's
        # more to say than CUT_OFF (a delegate that's still working).
        self.left: dict[str, str] = {}

    @contextlib.contextmanager
    def hold(self):
        """While a call that mustn't be cut off runs."""
        self.holding += 1
        try:
            yield
        finally:
            self.holding -= 1

    def try_cut(self) -> bool:
        if self.cut or self.holding or self.task is None or self.task.done():
            return False
        self.cut = self.task.cancel()
        return self.cut


def being_cut() -> "CuttableRun | None":
    """The current run, if it's being cut off right now (rather than stopped for good)."""
    run = current.get()
    return run if run is not None and run.cut else None


@contextlib.contextmanager
def finishes(cuttable: bool):
    """Around a tool call: unless it's cuttable, an interruption waits for it to return."""
    run = current.get()
    if run is None or cuttable:
        yield
        return
    with run.hold():
        yield


class Watcher:
    """Cuts off a turn's runs when you send it a message with Send now."""

    def __init__(self, broker: Any, job_id: str) -> None:
        self.broker, self.job_id = broker, job_id
        self.runs: set[CuttableRun] = set()

    async def watch(self) -> None:
        soon = min(0.1, settings.stop_poll)
        pending = False
        while True:
            await asyncio.sleep(soon if pending else settings.stop_poll)
            pending = False
            try:
                if not self.runs or not await self.broker.interrupt_requested(self.job_id):
                    continue
                if not steering.waiting(self.job_id, now=True):
                    continue  # picked up already: the request was for an earlier message
                if await self.broker.stop_requested(self.job_id):
                    return
            except Exception as e:  # a Valkey or database hiccup: look again
                log.warning("interrupt check for job %s failed: %s", self.job_id, e)
                continue
            for run in list(self.runs):
                run.try_cut()
            pending = any(not r.cut for r in self.runs)  # one is finishing a tool call

    async def run(self, coro, captured: list[ModelMessage]):
        """Await a model run that may be cut off; raises Interrupted if it is. `captured` is
        the run's live message list."""
        run = CuttableRun()
        token = current.set(run)
        try:
            run.task = asyncio.ensure_future(coro)  # copies the context: its tools see `run`
        finally:
            current.reset(token)
        self.runs.add(run)
        try:
            return await run.task
        except BaseException:
            me = asyncio.current_task()
            if not run.cut or (me is not None and me.cancelling()):
                raise  # it failed by itself, or the whole turn is being stopped
            raise Interrupted(*closed(captured, run.left), list(run.left.values())) from None
        finally:
            self.runs.discard(run)


def closed(messages: list[ModelMessage], left: dict[str, str] | None = None) -> tuple[list[ModelMessage], list[str]]:
    """A cut-off run's messages, every tool call answered so a model can carry on from them,
    and the calls that were cut off. PydanticAI keeps the results of the calls that finished
    (in a request marked interrupted)."""
    msgs = list(messages)
    done: list = []
    if msgs and isinstance(msgs[-1], ModelRequest) and msgs[-1].state == "interrupted":
        done = list(msgs.pop().parts)
    if not msgs or not isinstance(msgs[-1], ModelResponse):
        if done:
            msgs.append(ModelRequest(parts=done))
        return msgs, []
    answered = {getattr(p, "tool_call_id", None) for p in done}
    cut = [p for p in msgs[-1].parts if isinstance(p, ToolCallPart) and p.tool_call_id not in answered]
    parts = [*done, *(ToolReturnPart(p.tool_name, (left or {}).get(p.tool_call_id) or CUT_OFF,
                                     tool_call_id=p.tool_call_id) for p in cut)]
    if parts:
        msgs.append(ModelRequest(parts=parts))
    return msgs, [p.tool_name for p in cut]


def carry_on(messages: list[ModelMessage], said: Any) -> list[ModelMessage]:
    """The closed transcript with something from the user at the end of it."""
    if messages and isinstance(messages[-1], ModelRequest):
        last = messages[-1]
        return [*messages[:-1], dataclasses.replace(last, parts=[*last.parts, UserPromptPart(said)])]
    return [*messages, ModelRequest(parts=[UserPromptPart(said)])]
