"""The agent runtime: building agents from data, running turns and delegated tasks.

Work flows through Valkey streams as Job records:

* A **turn** job runs one turn of a conversation, using the thread owner's agent.
  Your messages, MQTT events and background-job reports all become turn jobs.
* A **task** job is a delegation. The assignee returns a structured WorkResult.

Any worker on any machine can run a job: agent definitions and job context live in
the shared database, conversation history lives in the shared LangGraph checkpointer,
and live activity goes out over Valkey pub/sub.

Delegation contract (this is what guarantees results come back):

* `delegate(..., background=False)` queues a task job and waits for its WorkResult,
  which comes back as the tool's return value. While it waits, the delegator gives
  up its worker slot so the delegate can run even on a single-slot worker.
* If the wait exceeds AHQ_DELEGATE_WAIT_TIMEOUT, or `background=True` was used, the
  job is a background job: when it finishes, a report turn is queued in the
  conversation the work came from, waking the conversation's owner to tell you.
* Failures, model errors and jobs abandoned after repeated worker crashes all produce
  a `failed` WorkResult, which is reported the same way.
"""

from __future__ import annotations

import asyncio
import re
import contextlib
import time
import dataclasses
import json
import logging
import weakref
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from pydantic_ai import (
    ToolReturn,
    Agent,
    FunctionToolset,
    ModelMessagesTypeAdapter,
    PrefixedToolset,
    RunContext,
    WrapperToolset,
    ModelRetry,
    capture_run_messages,
)
from pydantic_ai.capabilities import PrepareTools, ProcessHistory
from pydantic_ai.exceptions import (IncompleteToolCall, ModelConnectionError, ModelHTTPError, ModelRequestTimeout,
                                    ModelTimeoutError, OutputTokenLimitExceeded, UsageLimitExceeded)
from pydantic_ai.mcp import MCPToolset
from pydantic_ai.messages import (BinaryContent, ModelMessage, ModelRequest, ModelResponse, TextPart, ToolCallPart, ToolReturnPart,
                                  UserPromptPart)
from pydantic_ai.settings import ModelSettings
from pydantic_ai.usage import UsageLimits
from redis.exceptions import LockError, LockNotOwnedError, RedisError
from sqlmodel import select

from . import attachments as att
from . import knowledge_proposals as kprop
from . import activity, approvals, audit, clock, context, db, evals, knowledge, learning, profile, skills, slots, subagents, thinking, titles, video, voice_times
from . import budgets, deliveries, huddle_router, huddles, interrupt, kept, live_reply, nextactions, notifications, opened, readme_check, redact, reply_check, resources, scratchpad, speech_servers, speed, spoken, spoken_updates, steering, takestock, tool_offer, workitems
from .broker import Broker
from .config import settings
from .llm import build_agent_model, build_model_for, describe_model, vision_ref
from . import memory
from .telemetry import TRACER, current_traceparent, finish_step_span, job_span, message_span, set_output, step_span
from opentelemetry import trace
from .models import (
    AgentDef,
    Job,
    JobTrace,
    JobKind,
    JobStatus,
    Message,
    Role,
    LearningMode,
    MemoryKind,
    ModelProvider,
    ProfileProposal,
    KnowledgeCollection,
    KnowledgeProposal,
    SkillProposal,
    SubagentMode,
    ToolApproval,
    SubagentRequest,
    Thread,
    ToolServer,
    Transport,
    ProviderKind,
)
from .models import _id as _new_id

log = logging.getLogger("agent_hq.runtime")


class LockLost(Exception):
    """A turn lost its hold on the conversation (audit B1): the lock expired, so another turn
    may be writing the same history. The turn stops instead of writing over it."""


CLEANUP_WAIT_S = 10  # how long a cancelled turn may take to record where it got to

LOST_LOCK_MESSAGE = ("This turn was stopped because it lost its hold on the conversation (the worker "
                     "stalled or Valkey was unreachable for about a minute), so another turn could have "
                     "been writing to it at the same time. Nothing from it was saved. Send your message "
                     "again if you still need an answer.")

# The worker slot (semaphore) of the job running in the current task, if any.
slot_var: ContextVar[asyncio.Semaphore | None] = ContextVar("ahq_slot", default=None)


_taking_back: set[asyncio.Future] = set()  # keeps released_slot's tasks from being collected


@contextlib.asynccontextmanager
async def released_slot():
    """Give the current worker slot back while waiting on another job."""
    sem = slot_var.get()
    if sem is None:
        yield
        return
    sem.release()
    try:
        yield
    finally:
        if interrupt.being_cut() is not None:
            # You interrupted the wait. The job it waited for may hold the slot for a long
            # time yet, and the agent has your message to read now: go on without one, and
            # take the slot back when it comes free.
            back = asyncio.ensure_future(sem.acquire())
            _taking_back.add(back)
            back.add_done_callback(_taking_back.discard)
        else:
            await sem.acquire()


# --------------------------------------------------------------------------- types


MAX_FILES_PER_JOB = 20  # files one agent run may attach


class Source(BaseModel):
    """A page, document or file a result rests on, as the agent found it, so whoever reads
    the result can check it without looking it up again."""

    url: str = Field(description="The exact URL (or file path) you opened")
    title: str = Field(default="", description="Its headline or title, as shown")
    date_shown: str = Field(default="", description="The publication or update date the page "
                            "itself shows, verbatim; empty if it shows none")
    supports: str = Field(default="", description="The claim or fact in your result it supports")


class WorkResult(BaseModel):
    """What every delegated agent hands back to whoever delegated to it."""

    status: Literal["done", "partial", "failed"] = Field(
        description="done = task complete; partial = some progress; failed = could not do it")
    summary: str = Field(description="A few sentences the delegator can relay to the user")
    details: str = Field(default="", description="Supporting findings, data, links or logs")
    sources: list[Source] = Field(
        default_factory=list,
        description="Every page, document or file your findings rest on that you actually "
                    "opened, one entry each. Empty when the work used no outside sources.")


def sources_text(result: "WorkResult") -> str:
    """A result's sources as a Markdown block, or "" when it has none."""
    if not result.sources:
        return ""
    return "Sources:\n" + nextactions.source_lines([x.model_dump() for x in result.sources])


@dataclass
class RunDeps:
    thread_id: str              # the conversation this work belongs to
    agent_id: str               # the agent currently running
    depth: int = 0              # 0 = the agent you are chatting with
    chain: list[str] = field(default_factory=list)  # agent IDs in the current chain
    job_id: str | None = None   # the job being executed
    # The tool calls made in this run, kept with the job so a reflection can see them.
    trace: list[dict] = field(default_factory=list)
    # The web pages it opened, for the sources it forgets to list (app/opened.py).
    opened: list[dict] = field(default_factory=list)
    # What its tools returned, in full, to compare its reply with before it goes out
    # (app/reply_check.py): only in memory, and only while the job runs.
    read: list[dict] = field(default_factory=list)
    reply_checked: bool = False  # only once per job
    # Jobs handed out in an earlier turn whose results it asked for (wait_for_job).
    collected: set[str] = field(default_factory=set)
    # In a test run (app/evals.py): answers tool calls from a recording instead of your lab.
    replay: Any = None
    # Files given with this turn or task (Attachment IDs), see app/attachments.py.
    attachment_ids: list[str] = field(default_factory=list)
    # Work started by an outside event (a webhook or MQTT): tools that aren't marked read-only ask
    # first, even where the rules say allow. Passed on to delegated work and report-backs.
    cautious: bool = False
    # Scratch-pad notes of a run with no job (a test run): kept here, not in Valkey.
    pad: list[str] = field(default_factory=list)
    # Tools on demand (app/tool_offer.py): the ones this job loaded, kept for all its steps,
    # and the ones not offered on the last request.
    loaded_tools: set[str] = field(default_factory=set)
    hidden_tools: set[str] = field(default_factory=set)
    shown_tools: set[str] = field(default_factory=set)
    # Working one next action of a plan right now: work it delegates is marked from_step,
    # so the delegate's planner knows it's already a step of a plan (app/nextactions.py).
    in_step: bool = False
    # Messages you sent while this run was going that it has taken (app/steering.py), so a
    # run that has to start over (a fallback, a restart) is given them again.
    heard: list[dict] = field(default_factory=list)
    # Cuts off this turn's runs for a message sent with Send now (app/interrupt.py). None
    # where that isn't possible: delegated tasks, test runs.
    watcher: Any = None
    # Jobs this turn was waiting on when you interrupted it: they go on, and report back when
    # the turn is over unless the agent collects them with wait_for_job first.
    left_working: set[str] = field(default_factory=set)
    # A README that didn't match its files was sent back (app/readme_check.py): only once per job.
    readme_sent_back: bool = False
    # The next action being worked: what it has to do and when it's done. Whether this run
    # looked at anything, and whether the fallback model took it over (see _work_step).
    step_task: str = ""
    looked: bool = False
    took_over: bool = False
    # Out of model requests, with a few more to hand over what there is: nothing is sent back.
    wrapping_up: bool = False
    # Voice mode: the user hears the reply, sentence by sentence (app/spoken.py).
    voice: bool = False


def _first_sentence(text: str, n: int) -> str:
    """The first sentence of `text` on one line, at most about n characters, for a memory.
    Markdown emphasis and headings are dropped: they're noise in a one-line note."""
    flat = " ".join(re.sub(r"[#*`>]+", " ", text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", flat)
    out = m.group(1) if m and len(m.group(1)) <= n else flat
    return out if len(out) <= n else out[:n].rsplit(" ", 1)[0] + " …"


def _brief(value: Any, n: int = 300) -> str:
    try:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
    except Exception:
        text = str(value)
    return text if len(text) <= n else text[:n] + "…"


def _json_safe(value: Any) -> Any:
    """Plain JSON for the database: pydantic models as dicts, anything else odd as text."""
    def default(o: Any) -> Any:
        return o.model_dump(mode="json") if hasattr(o, "model_dump") else str(o)
    return json.loads(json.dumps(value, default=default))


def save_trace(job_id: str | None, trace: list[dict]) -> None:
    """Keep a job's tool calls with the job (the last 60, abbreviated) and in full in a
    JobTrace (for a couple of weeks) so the reply can become a test case."""
    if not job_id or not trace:
        return
    try:
        # Secrets an agent typed or read (a sign-in, a config file) are masked first (audit B8).
        brief = redact.value(_json_safe([{k: v for k, v in t.items() if not k.endswith("_full")}
                                         for t in trace[-60:]]))
        full = redact.value(_json_safe([{"tool": t["tool"], "args": t.get("args_full", {}),
                                         "result": t.get("result_full"), "error": t.get("error")}
                                        for t in trace[-100:]]))
        with db.session() as s:
            job = s.get(Job, job_id)
            if job is not None:
                job.meta = {**(job.meta or {}), "trace": brief, "tool_calls": len(trace),
                            "notes": sum(t["tool"] == "note" and not t.get("error") for t in trace)}
                s.add(job)
            row = s.get(JobTrace, job_id) or JobTrace(job_id=job_id)
            row.steps = full
            s.add(row)
            s.commit()
    except Exception as e:  # never let bookkeeping break a run
        log.warning("could not save the tool trace of job %s: %s", job_id, e)


GENERIC_RULES = """\
Operating rules:
- You may delegate to the team members listed below with the `delegate` tool. Pick by
  their descriptions. Write the task so it stands on its own: they do not see this chat.
  Everything in it reads as a fact to them, so put in what the user said, in their words, and
  no detail you only believe. What has to be found out is part of the task: "the weather for
  ZIP code 12345; find out which town that is".
- By default `delegate` waits and returns the team member's result to you. Use
  background=true only for long work; you will be woken in this conversation with the
  result when it finishes.
- You are accountable for delegated work: always report its outcome (including failures)
  back to whoever asked you.
- Make clear who did the work. Say whom you delegated to and what they reported, in your
  own words ("I asked Scarlett to check the feeds; she found..."). Never present a team
  member's result, or their failure, as if you had done it yourself. If they failed, say
  so, and suggest a next step if you can.
- Report only what your team actually returned (or what you know yourself). Never invent
  articles, sources, links, quotes, figures or dates to fill a gap. If you got fewer
  results than were asked for, say how many and stop there.
- If a team member fails at the same task twice, don't keep re-delegating it: report what
  happened and what you'd suggest instead.
- A result's `sources` are the pages and files the team member actually opened, with the
  dates they show: check claims against those instead of asking for the research again.
  If a source you need is missing or incomplete, delegate only that gap (name the claim
  and what's missing); don't send the whole task back to be redone or audited.
- A source marked "opened, but not listed by the agent" is a page they read without saying
  what for. A finding that names a publisher or date but has no link probably came from one:
  match it by title and date. If you can't, keep an important finding and say its link is
  missing, rather than leaving it out.
- Keep the user's actual question in the task. If it's about what something looks like (a
  picture, a chart, a screen), ask for the image itself to be examined, not only the text.
"""


# --------------------------------------------------------------------------- data helpers


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _agent_name(agent_id: str | None) -> str:
    try:
        return load_agent(agent_id).name if agent_id else ""
    except LookupError:
        return ""


def load_agent(agent_id: str) -> AgentDef:
    with db.session() as s:
        a = s.get(AgentDef, agent_id)
        if a is None:
            raise LookupError(f"agent {agent_id} not found")
        return a


def load_job(job_id: str) -> Job | None:
    with db.session() as s:
        return s.get(Job, job_id)


def update_job(job_id: str, **fields: Any) -> Job:
    with db.session() as s:
        job = s.get(Job, job_id)
        for k, v in fields.items():
            setattr(job, k, v)
        s.add(job)
        s.commit()
        s.refresh(job)
        return job


def allowed_delegates(agent: AgentDef) -> list[AgentDef]:
    if not agent.delegates:
        return []
    with db.session() as s:
        rows = s.exec(select(AgentDef).where(AgentDef.enabled == True,  # noqa: E712
                                             AgentDef.is_subagent == False)).all()  # noqa: E712
    if "*" in agent.delegates:
        return [r for r in rows if r.id != agent.id]
    return [r for r in rows if r.id in agent.delegates and r.id != agent.id]


def find_delegate(agent: AgentDef, name: str) -> AgentDef | None:
    key = name.strip().lower()
    for d in allowed_delegates(agent):
        if d.name.lower() == key or d.id == name:
            return d
    return None


# A tool server's error ("old_text isn't in engine.py") goes back to the model as a failed
# tool result (tool_error_behavior="failed") instead of a retry: retries are capped at 3 per
# tool, and a model working through a big file can miss with edit_file more often than that.
# The 2026-11-18 run died on the fourth miss with no reply at all. Repeated failures are
# still bounded by the run's request limit.
#
# Names the chat a call belongs to. A workbench gives each chat its own folder with it,
# so a new chat starts with an empty workspace (see workbench/workbench_mcp.py).
CHAT_HEADER = "X-AgentHQ-Chat"
# How long to wait for a workbench call. The workbench ends a run at its own limit (30
# minutes, WORKBENCH_MAX_TIMEOUT), so this only has to be longer. Seen 2026-12-16: every call
# was cut off at pydantic-ai's 5 minutes, whatever timeout the agent had asked for.
WORKBENCH_READ_TIMEOUT = 1860.0


def mcp_toolset(srv: ToolServer, chat: str | None = None) -> MCPToolset:
    # The server's own instructions go to the model for the servers Agent HQ runs itself
    # (a workbench's or desktop's, resource_id set). Seen 2026-12-08: pydantic-ai leaves
    # them out by default, so none of the workbench's guidance (the workspace and relative
    # paths, the venv on PATH, read_file over sed, batching calls) ever reached the model;
    # only the tool descriptions did. Other servers' instructions stay out: a catalog
    # server's text isn't ours to put in every prompt.
    own = bool(srv.resource_id)
    if srv.transport == Transport.http:
        if not srv.url:
            raise ValueError(f"tool server {srv.name} has no URL")
        headers = {}
        if srv.headers:
            from .webhooks import unseal

            headers = {k: unseal(v) for k, v in srv.headers.items()}
        if chat and not srv.desktop:
            headers[CHAT_HEADER] = chat
        patient = ({"read_timeout": WORKBENCH_READ_TIMEOUT}
                   if not srv.desktop and f":{resources.WORKBENCH_MCP_PORT}/" in srv.url + "/" else {})
        return MCPToolset(srv.url, id=srv.name, headers=headers or None, tool_error_behavior="failed",
                          include_instructions=own, **patient)
    if not srv.command:
        raise ValueError(f"tool server {srv.name} has no command")
    config = {"mcpServers": {srv.name: {"command": srv.command, "args": srv.args, "env": srv.env}}}
    return MCPToolset(config, id=srv.name, tool_error_behavior="failed", include_instructions=own)


def agent_tool_servers(agent: AgentDef) -> list[ToolServer]:
    """The servers ticked on the agent, then those every agent gets (all_agents)."""
    with db.session() as s:
        servers = [s.get(ToolServer, i) for i in agent.tool_server_ids or []]
        ticked = {srv.id for srv in servers if srv is not None}
        servers += [srv for srv in s.exec(select(ToolServer).where(ToolServer.all_agents == True)  # noqa: E712
                                          .order_by(ToolServer.name)).all()
                    if srv.id not in ticked and not srv.desktop]
    return [srv for srv in servers if srv is not None and srv.enabled]


def desktop_servers(agent: AgentDef) -> list[ToolServer]:
    return [srv for srv in agent_tool_servers(agent) if srv.desktop]


class ToolServerUnreachable(RuntimeError):
    """An agent's tool server could not be reached when a run started."""

    def __init__(self, server: str, where: str, reason: str) -> None:
        super().__init__(f"Can't reach tool server {server} ({where}): {reason}. "
                         "Check that it is running, or untick it on the agent.")
        self.server = server


def _root_reason(exc: BaseException) -> str:
    """The innermost message of an exception chain (e.g. All connection attempts failed)."""
    seen: set[int] = set()
    e: BaseException | None = exc
    last = exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        last = e
        e = e.__cause__ or e.__context__
    return str(last) or type(last).__name__


@dataclass
class ReachableToolset(WrapperToolset):
    """Names the tool server when connecting to it fails, instead of a bare connect error."""

    server_name: str = ""
    where: str = ""
    resource_id: str | None = None  # the desktop or workbench serving it, if any

    async def __aenter__(self):
        # Agent HQ may be recreating its container on a rebuilt image: wait for the new one.
        await resources.wait_while_updating(self.resource_id)
        try:
            return await super().__aenter__()
        except Exception as e:
            raise ToolServerUnreachable(self.server_name, self.where, _root_reason(e)) from e


def server_slug(name: str) -> str:
    """A tool server's name as a tool-name prefix: lab-monitoring -> lab_monitoring."""
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def original_tool_name(srv: ToolServer, name: str, renamed: dict | None = None) -> str:
    """The server's own name for a tool as the agent sees it: as DistinctNamesToolset
    renamed it (`renamed`), or without the server prefix (Prefix tool names)."""
    if renamed and name in renamed:
        name = renamed[name]
    if srv.prefix_tools and name.startswith(f"{srv.name}_"):
        return name[len(srv.name) + 1:]
    return name


@dataclass
class DistinctNamesToolset(WrapperToolset):
    """Two of an agent's tool servers may serve a tool of the same name when Prefix tool names
    is off (every lab tools instance has `capabilities`, say). The agent would then fail to
    start. Instead, a tool whose name a server earlier in the agent's list already uses is
    renamed <server>_<tool> (lab-monitoring's becomes lab_monitoring_capabilities), and its
    description says which server it comes from. Calls reach the server under its own name,
    so approval rules and the server itself see the name they know."""

    server_name: str = ""
    earlier: list = field(default_factory=list)  # the agent's servers before this one (as built)
    renamed: dict = field(default_factory=dict)   # new name -> the server's own name

    async def _taken(self, ctx) -> set[str]:
        names: set[str] = set()
        for ts in self.earlier:
            try:
                names |= set((await ts.get_tools(ctx)).keys())
            except Exception:  # a server that's down has no names to clash with
                continue
        return names

    async def get_tools(self, ctx):
        tools = await super().get_tools(ctx)
        if not self.earlier:
            return tools
        taken = await self._taken(ctx)
        if not taken & set(tools):
            return tools
        out: dict = {}
        base = server_slug(self.server_name)
        for name, tool in tools.items():
            if name not in taken:
                out[name] = tool
                continue
            new, n = f"{base}_{name}", 2
            while new in taken or new in tools or new in out:
                new, n = f"{base}_{name}_{n}", n + 1
            self.renamed[new] = name
            desc = tool.tool_def.description or ""
            out[new] = dataclasses.replace(tool, toolset=self, tool_def=dataclasses.replace(
                tool.tool_def, name=new, description=f"(From {self.server_name}.) {desc}".strip()))
        return out

    async def call_tool(self, name, tool_args, ctx, tool):
        original = self.renamed.get(name, name)
        if original != name:
            ctx = dataclasses.replace(ctx, tool_name=original)
            tool = dataclasses.replace(tool, tool_def=dataclasses.replace(tool.tool_def, name=original))
        return await super().call_tool(original, tool_args, ctx, tool)


def build_tool_toolsets(agent: AgentDef, wrap=None, chat: str | None = None) -> list[tuple[Any, str | None]]:
    """[(toolset, desktop server id or None)] for the agent's MCP servers; chat is the
    conversation the run belongs to (workbenches keep a folder per chat).

    `wrap(toolset, server)` is applied to each server's toolset before its tool names are
    prefixed (the approval check uses it, so it sees the server's own tool names).
    """
    out = []
    for srv in agent_tool_servers(agent):
        ts = ReachableToolset(mcp_toolset(srv, chat), server_name=srv.name,
                              where=srv.url or srv.command or "no address", resource_id=srv.resource_id)
        if wrap is not None:
            ts = wrap(ts, srv)
        # ahq_* tools are for Agent HQ itself (e.g. moving attachments to a workbench).
        shown = set(srv.shown_tools or [])
        ts = ts.filtered(lambda ctx, td, shown=shown: not td.name.startswith("ahq_")
                         and (not shown or td.name in shown))
        final = PrefixedToolset(ts, srv.name) if srv.prefix_tools else ts
        if out:  # a name an earlier server already uses gets this server's name in front
            final = DistinctNamesToolset(final, server_name=srv.name, earlier=[t for t, _ in out])
        final.ahq_server = srv  # which server it is (run_with_tools needs its rules)
        final.ahq_renamed = final.renamed if isinstance(final, DistinctNamesToolset) else {}
        out.append((final, srv.id if srv.desktop else None))
    return out


DESKTOP_RULES = """Desktop handoff:
- If a web page needs a login, a CAPTCHA, an MFA code or anything else only the user
  should do, call `ask_user_to_take_over` with a short reason. It waits until the user
  hands the desktop back, then you continue. Never ask for passwords in chat.
- If a desktop tool says the user has control, stop using the desktop; tell whoever you
  report to that you are waiting for the user."""

VISION_RULES = """\
Seeing the screen:
- You cannot see screenshots yourself. Use `look` to ask questions about what is on the
  screen, and `locate` / `click_on` to act on things by describing them.
- For web pages, prefer the browser_* tools when you have them: call `browser_snapshot`
  to read the page as text and act on elements by their ref. Use `look` for things that
  are genuinely visual: charts and graphs, and photos or illustrations, especially when
  the question is what something looks like. Scroll the image into view first, then ask
  `look` a specific question about it."""

NO_VISION_RULES = """\
Images: no vision model is set for you. Unless your own model can view the screenshots
your tools return, you can only read text (page snapshots, alt text, captions). If a task
depends on what an image, photo, chart or the screen looks like and you can't view it,
report status "partial": give what the text says (captions and alt text count) and state
plainly that answering fully needs a vision model, which the user can set for you under
Settings → Agents. Don't report that something isn't there just because the text doesn't
mention it."""

ESCALATE_RULES = """\
If the task is beyond you (you keep failing, or it needs stronger reasoning), call
`escalate` with a short reason instead of guessing. A stronger model will take over."""


WORK_RULES = """\
Your turn ends the moment you reply without calling a tool, and nothing more happens until
the user writes again. So never end a reply with a plan or a promise ("I'll now build...",
"Next I'll...", "I'm starting with..."): make those tool calls now, in this same turn. Reply
in text only when the work is done, you are blocked, or you need the user to answer a
question; if you ask one, end your reply with it.

Each response you send counts against a limit on model requests per turn; tool calls
don't. When several tool calls don't depend on each other (reading three files, sending
the finished files), make them all in one response. To change several places in one file,
make one edit_file call with an edits list rather than one call per change.

Keep what you were told apart from what you think. Use names, places, numbers and codes as they
were given, and don't add what you believe one stands for: a ZIP code doesn't get a town, or a
part number a maker, until something you looked up says so. If a guess helps, call it a guess."""

# A text-only reply whose last paragraph announces work ("I'll now build ...") but asks
# nothing: the model meant to keep going and stopped. Offers ("if you want, I'll ...",
# "let me know") are fine endings and are not caught.
_PROMISE = re.compile(
    r"\b(i'?ll|i will|i'?m going to|i am going to|let me|i'?m (?:now )?(?:starting|beginning|about to)"
    r"|i am (?:now )?(?:starting|beginning)|next,? i|now i'?ll|starting with)\b", re.I)
_OFFER = re.compile(r"\b(if you(?:'d)? (?:like|want|prefer)|let me know|want me to|shall i|should i)\b", re.I)
# An offer that waits on the user, however it's put: "If anything looks off, tell me and I'll
# tune it" (seen 2026-12-17: a finished reply was sent back for it).
_WAITS_ON_USER = re.compile(r"\b(if|once you|when you|whenever you|should you|tell me|say the word|just ask|just say)\b",
                            re.I)
# A reply that's sent back stays in the history the model sees, so it takes it as delivered:
# the next one began "the last validation message appears to be automated noise. Here is the
# final delivery again". What it writes next is all the user gets.
UNSEEN = (" That reply was not sent: nobody has seen it. What you write next is the whole reply, so "
          "write it in full, as if for the first time, and don't mention this check.")
CONTINUE_NUDGE = (
    "You said what you are going to do but made no tool call, so none of it has happened and "
    "the turn would end here. Do the work now by calling your tools. Reply in text only when "
    "it is finished, you are blocked, or you need the user to answer a question. If it is "
    "finished already, reply again without announcing more work." + UNSEEN)
# The cut-off reply stays in the history the model sees on the retry. Told only to be
# "shorter", models took it as already delivered and wrote just the rest: a delegate's
# WorkResult then held only its last sections, and the first ones were lost.
TRUNCATED_NUDGE = (
    "Your reply was cut off: it hit the length limit for one response (your output limit, or "
    "the end of your context window). That reply has been thrown away and nobody will see any "
    "of it, so don't continue where it stopped. Think less, then either take the next step now "
    "with a tool call, or write your whole answer again from the beginning, shorter: keep every "
    "finding and its source, drop the rest. If you kept notes, call read_notes and write from "
    "them. Write big files in parts (one file per module, or append) rather than all at once.")
MAX_CONTINUE_NUDGES = 2  # under the agent's output retries (3), so a stubborn model still answers


# Markdown links the user can't open: sandbox:/work/game.py (ChatGPT's habit), file:...,
# or a bare path on the agent's workbench or desktop.
_DEAD_LINK = re.compile(r"\[[^\]]*\]\(\s*<?(?!(?:https?|mailto):|#)([^)\s>]+)")
FILE_LINK_NUDGE = (
    "Your reply links to files by path ({links}). The user can't open those: they only get files "
    "you send. Send each one with send_from_workbench (or create_file for text you write), then "
    "reply again without links to file paths; name the files instead." + UNSEEN)
SENT_LINK_NUDGE = (
    "Your reply links to files you already sent ({links}). They already appear with your reply, "
    "so don't send them again: reply once more without those links, and name the files instead."
    + UNSEEN)
_SENDS_FILES = ("send_from_workbench", "send_from_desktop", "create_file")


def _sent_files(messages: list[ModelMessage]) -> set[str]:
    """What this turn already sent the user: attachment IDs, file names and paths."""
    since = 0
    for i, m in enumerate(messages):
        if isinstance(m, ModelRequest) and any(isinstance(p, UserPromptPart) for p in m.parts):
            since = i
    sent: set[str] = set()
    for m in messages[since:]:
        for p in m.parts:
            if isinstance(p, ToolCallPart) and p.tool_name.endswith(_SENDS_FILES):
                args = p.args_as_dict() if hasattr(p, "args_as_dict") else (p.args or {})
                for v in (args.get("path"), args.get("name")):
                    if v:
                        sent |= {str(v), PurePosixPath(str(v)).name}
            elif isinstance(p, ToolReturnPart) and p.tool_name.endswith(_SENDS_FILES) \
                    and isinstance(p.content, dict):
                sent |= {str(p.content[k]) for k in ("attachment", "name") if p.content.get(k)}
    return sent


def file_link_nudge(output: str, messages: list[ModelMessage]) -> str | None:
    """The nudge for a reply that links to files, or None when it doesn't. A link to a file
    this turn already sent (attachment:att_..., or its path) only needs taking out; telling
    the model to send it would make it send the file a second time."""
    links = dead_file_links(output)
    if not links:
        return None
    sent = _sent_files(messages)

    def already(link: str) -> bool:
        ref = link.split(":", 1)[1] if link.startswith(("attachment:", "sandbox:", "file:")) else link
        ref = ref.removeprefix("//")
        return ref in sent or PurePosixPath(ref).name in sent
    unsent = [l for l in links if not already(l)]
    if not unsent:
        return SENT_LINK_NUDGE.format(links=", ".join(links[:5]))
    return FILE_LINK_NUDGE.format(links=", ".join(unsent[:5]))


# Tools that change code, and tools that run it, by name (workbench tools come prefixed
# with their server's name, e.g. workbench-2_edit_file).
_CHANGES_CODE = ("write_file", "edit_file", "save_script")
_RUNS_CODE = ("run_python", "run_shell", "run_script", "try_in_terminal")
# Changes to these don't need a run to prove them.
_NOT_CODE = (".md", ".txt", ".rst", ".csv", ".log")
# A reply may say plainly that it couldn't test; then it isn't sent back.
_SAYS_UNTESTED = re.compile(r"not testable|untested|(?:can'?t|cannot|couldn'?t|could not) (?:be )?(?:test|run)",
                            re.I)
UNTESTED_NUDGE = (
    "You changed {files} since you last ran anything, so this reply would report work you "
    "haven't checked. Run the code or its tests now (run_shell or run_python), read the "
    "result and fix what fails. If it can't run in the workbench, say so plainly in your "
    "reply and tell the user how to test it." + UNSEEN)


# A step that's done when something looks right, in any kind of work: a chart, a page, a
# document, a screen. Seen 2026-12-19: a step to verify pictures made them, counted their
# pixels by colour, and reported that they looked right; nobody had looked.
# A file that was looked at says so itself (see() in _attachments_toolset), so a look that went
# wrong doesn't count; these are the rest, and any desktop's own screenshot tool.
SEES = ("look", "locate")
_BY_EYE = re.compile(
    r"\b(?:looks?\s+(?:like|right|correct|good|clean|as\b)|visual(?:ly)?\b|visibl[ey]\b|recogni[sz]abl[ey]|legibl[ey]|screenshots?"
    r"|(?:image|picture|video|animation|recording|render(?:ing|ed)?|png|chart|diagram|frame|screen)s?\s+(?:clearly\s+)?shows?|overlap(?:s|ping)?|garbled"
    r"|misaligned|cut off|appearance)\b", re.I)
_NOT_SEEN = re.compile(r"\b(?:not|never|n't|nobody|no one|unable|no way)\b[^.\n]{0,60}\b(?:look|see|seen|view|visual)|\bunseen\b", re.I)
LOOK_NUDGE = (
    "This step is done when something looks right (\"{check}\"), and you haven't looked at anything. Counting pixels, "
    "checking sizes or reading the code that draws it doesn't show how it looks. Look now: `look_at_file` for a picture "
    "or PDF on your workbench or desktop (make a PNG of it first if there's none), `look_at_attachment` for a file in the "
    "conversation, `look` for a desktop, `watch_video` for something that moves, if you have it. Ask what is there before asking whether it's right, fix what's wrong, then hand "
    "in your result. If you can't, say plainly that nobody has seen it.")
NO_EYES_NUDGE = (
    "This step is done when something looks right (\"{check}\"), and you have no way to see pictures. Don't report that it "
    "looks right: hand in your result again, saying what you checked instead and that nobody has seen it yet.")


def unseen_check(task: str, report: str, *, looked: bool, can_see: bool) -> str | None:
    """The nudge for a step judged by eye that nobody looked at, or None."""
    done = re.split(r"\bdone when\b\s*:?", task or "", flags=re.I)
    check = done[-1].strip() if len(done) > 1 else ""
    if looked or not _BY_EYE.search(check) or _NOT_SEEN.search(report or ""):
        return None
    return (LOOK_NUDGE if can_see else NO_EYES_NUDGE).format(check=_brief(check, 200))


def untested_changes(messages: list[ModelMessage]) -> list[str]:
    """Code files this turn changed after the last time it ran anything (empty: none)."""
    since = 0
    for i, m in enumerate(messages):
        if isinstance(m, ModelRequest) and any(isinstance(p, UserPromptPart) for p in m.parts):
            since = i
    changed: list[str] = []
    for m in messages[since:]:
        if not isinstance(m, ModelResponse):
            continue
        for p in m.parts:
            if not isinstance(p, ToolCallPart):
                continue
            if p.tool_name.endswith(_RUNS_CODE):
                changed = []
            elif p.tool_name.endswith(_CHANGES_CODE):
                args = p.args_as_dict() if hasattr(p, "args_as_dict") else (p.args or {})
                path = str(args.get("path") or args.get("name") or "a file")
                if not path.lower().endswith(_NOT_CODE) and path not in changed:
                    changed.append(path)
    return changed


def dead_file_links(text: str) -> list[str]:
    """Links in a reply that point at files instead of web pages."""
    return _DEAD_LINK.findall(text or "")


def announces_unstarted_work(text: str) -> bool:
    """True when a final reply promises work it didn't do (see _PROMISE)."""
    body = (text or "").strip()
    if not body or body.endswith("?"):
        return False
    last = re.split(r"\n\s*\n", body)[-1]
    if _OFFER.search(last):
        return False
    for sentence in re.split(r"(?<=[.!?])\s+", last):
        promise = _PROMISE.search(sentence)
        if promise and not _WAITS_ON_USER.search(sentence[:promise.start()]):
            return True
    return False


def _resume_point(messages: list) -> list:
    """The messages of a failed run, cut back to the last complete exchange so another
    model can carry on: drop a trailing response whose tool calls never got results."""
    msgs = list(messages)
    while msgs and isinstance(msgs[-1], ModelResponse):
        msgs.pop()
    return msgs


# A fallback that inherits a long failed run starts with its truncated, re-read transcript
# and spends its own request budget re-learning the files (seen 2026-11-19: 150 requests of
# re-reads). Past this many tool calls it starts fresh with a short brief instead.
FRESH_START_AFTER_TOOL_CALLS = 12
_FILE_TOOLS = ("write_file", "edit_file", "append_file", "create_file")


def turn_tool_calls(messages: list) -> list[ToolCallPart]:
    return [p for m in messages if isinstance(m, ModelResponse)
            for p in m.parts if isinstance(p, ToolCallPart)]


def handover_brief(messages: list, clip: int = 600) -> str:
    """What a failed run did, in a few lines, for a model taking over from scratch: the
    files it wrote or edited, how many calls of each tool it made, and its last words."""
    calls = turn_tool_calls(messages)
    files: dict[str, int] = {}
    counts: dict[str, int] = {}
    for c in calls:
        counts[c.tool_name] = counts.get(c.tool_name, 0) + 1
        if c.tool_name.endswith(_FILE_TOOLS):
            try:
                args = c.args_as_dict()
            except Exception:
                continue
            path = args.get("path") or args.get("file_path") or args.get("name")
            if isinstance(path, str) and path:
                files[path] = files.get(path, 0) + 1
    lines = [f"- {len(calls)} tool calls: " + ", ".join(
        f"{name} ×{n}" for name, n in sorted(counts.items(), key=lambda kv: -kv[1]))]
    if files:
        lines.append("- Files it wrote or edited: " + ", ".join(
            f"{path} ({n}×)" for path, n in files.items()))
    said = [p.content for m in messages if isinstance(m, ModelResponse)
            for p in m.parts if isinstance(p, TextPart) and p.content.strip()]
    if said:
        last = said[-1].strip()
        lines.append("- Its last words: " + (last[:clip] + "…" if len(last) > clip else last))
    return "\n".join(lines)


CARRY_ON = "[You were interrupted. Carry on from here.]"
JOB_LOOK_S = 10  # seconds between looks at a job wait_for_job waits for


def cut_brief(cut: "interrupt.Interrupted") -> tuple[bool, str]:
    """Whether an interrupted next action had done anything, and what, for the plan."""
    if not turn_tool_calls(cut.messages):
        return False, "Nothing yet."
    lines = [handover_brief(cut.messages)]
    if cut.calls:
        lines.append("- Cut off partway, so check whether it took effect: " + ", ".join(cut.calls))
    return True, "\n".join([*lines, *(f"- {x}" for x in cut.left)])


class Escalation(Exception):
    """Raised by the escalate tool to hand the run to the agent's fallback model."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _find_exc(exc: BaseException | None, kind: type) -> BaseException | None:
    """The first exception of `kind` in exc, its group members or its cause/context chain.

    Walks iteratively and visits each exception once: exception chains can loop (an
    ExceptionGroup re-raised "from" its own leaf's cause, as fastmcp's connection errors
    are), which made the old recursive version run until RecursionError and hide the
    real failure.
    """
    seen: set[int] = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, kind):
            return e
        stack.append(e.__context__)
        stack.append(e.__cause__)
        stack.extend(reversed(list(getattr(e, "exceptions", ()) or ())))
    return None


def has_vision(agent: AgentDef) -> bool:
    return bool(vision_ref(agent)[1]) and bool(desktop_servers(agent))


def memory_on(agent: AgentDef) -> bool:
    return agent.memory_enabled and memory.get_settings()["enabled"]


MEMORY_RULES = """\
Long-term memory:
- Relevant memories may come with the user's message. Treat them as leads to verify, not facts.
- Use `remember` for things worth knowing next time (how the environment is set up, what
  fixed a problem, the user's preferences). One clear, self-contained statement each.
  Never use it for notes about the task you're doing now or how you plan to answer.
- Use `forget` when you find a memory is wrong or outdated, `confirm` when you verify one,
  and `recall` to search for more."""


DEFAULT_REQUEST_LIMIT = 50  # PydanticAI's own default, kept for agents that don't set one


def has_fallback(agent: AgentDef) -> bool:
    return bool(agent.fallback_model)


def limit_settings(agent: AgentDef, *, on_fallback: bool = False, timed: bool = False) -> dict[str, Any]:
    """The agent's guardrails as model settings. They apply to its main model only: the
    fallback is what takes over when they trip. `timed`: the model is a speed.TimedModel,
    which enforces the fixed request time limit itself (after any provider slot is held)."""
    if on_fallback:
        return {}
    out: dict[str, Any] = {}
    if agent.max_output_tokens:
        out["max_tokens"] = int(agent.max_output_tokens)
        # Ollama answers a tool call cut off at max_tokens with a 500, which the SDK would
        # quietly send again (another 5 minutes on a local GPU, the same cut-off likely).
        # Make one attempt and let _run_agent retry knowing why: see CUT_OFF_NOTE.
        out["max_retries"] = 0
    if agent.request_timeout_s and not agent.request_timeout_auto and not timed:
        # One deadline for the whole request, SDK retries included: a stuck local model
        # gets cut off once, not retried until three timeouts have passed. (Automatic:
        # speed.TimedModel sets each request's deadline from the model's measured speed.)
        out["request_timeout"] = float(agent.request_timeout_s)
    return out


def ran_out(e: BaseException) -> str | None:
    """Why a run failed, when the cause is the model thinking or writing past a limit
    (rather than an error a second try on the same model can't fix)."""
    if _find_exc(e, IncompleteToolCall) is not None:
        return None  # a tool call cut off mid-arguments: thinking less won't shorten the file
    if _find_exc(e, OutputTokenLimitExceeded) is not None:
        return "it used up its output limit before answering"
    if _find_exc(e, ModelRequestTimeout) is not None or _find_exc(e, ModelTimeoutError) is not None:
        return "its request ran past the time limit"
    return None


def server_failed(e: BaseException) -> bool:
    """A 5xx from the model server, such as Ollama's answer to a tool call cut off at the
    output limit."""
    err = _find_exc(e, ModelHTTPError)
    return err is not None and err.status_code >= 500 and not server_down(e)


_SERVER_DOWN = re.compile(r"killed|SIGKILL|out of memory|\bOOM\b|RAM critical|restarting|"
                          r"shutting down|engine (?:is )?(?:not running|stopped|exited|crashed)", re.I)


def server_down(e: BaseException) -> bool:
    """The model server itself went away: a refused or dropped connection, a 502 or 503,
    or a 500 saying its engine died. Not a reply to this request, so trying again once the
    server is back is worth it. Seen 2026-12-10: Basalt's engine was killed when einstein ran
    short of memory; the 500 was taken for a malformed tool call and retried at once, three
    connection errors followed within a second while Basalt restarted, and the step went to
    the fallback model."""
    if _find_exc(e, ModelConnectionError) is not None:
        return True
    err = _find_exc(e, ModelHTTPError)
    if err is None:
        return False
    if err.status_code in (502, 503):
        return True
    return err.status_code >= 500 and bool(_SERVER_DOWN.search(f"{err.body} {err}"))


SERVER_RECOVERY_WAIT_S = 180   # how long to wait for a self-hosted model server to come back
SERVER_POLL_S = 5
MAX_SERVER_RESTARTS = 2        # per run: a server that keeps dying is left to the fallback

SERVER_BACK_NOTE = (
    "[Your model server restarted while you were working, so your last response was lost. "
    "Nothing you did before it is lost: carry on from where you were. If you were in the "
    "middle of a file change, check the file first.]")


async def wait_for_model_server(provider_id: str | None) -> float | None:
    """Wait for a self-hosted model server (Ollama, or an OpenAI-compatible one such as
    Basalt) to answer again. Seconds waited, or None when it isn't self-hosted or didn't
    come back within SERVER_RECOVERY_WAIT_S."""
    import httpx

    from .llm import ollama_root

    if not provider_id:
        return None
    with db.session() as s:
        p = s.get(ModelProvider, provider_id)
    if p is None:
        return None
    if p.kind == ProviderKind.ollama:
        url, headers = f"{ollama_root(p)}/api/tags", {}
    elif p.kind == ProviderKind.openai_compatible and p.base_url:
        url = p.base_url.rstrip("/") + "/models"
        headers = {"Authorization": f"Bearer {p.api_key}"} if p.api_key else {}
    else:
        return None  # a cloud service: the fallback is the better bet
    started = time.monotonic()
    async with httpx.AsyncClient(timeout=SERVER_POLL_S) as c:
        while time.monotonic() - started < SERVER_RECOVERY_WAIT_S:
            try:
                r = await c.get(url, headers=headers)
                if r.status_code < 500:
                    return time.monotonic() - started
            except httpx.HTTPError:
                pass
            await asyncio.sleep(SERVER_POLL_S)
    return None


# Seen 2026-12-07: the server refused a prompt longer than its window (see
# context.overflow_limit). Older tool results are shortened for the retry.
CONTEXT_OVERFLOW_NOTE = (
    "[Your last request was too long for the model's context window, so older tool results "
    "have been shortened or removed. Re-read anything you still need with a narrow read (a line "
    "range or a search), then carry on with the task.]")


# Seen 2026-11-18: Qwen started writing a whole game file in one write_file call, hit its
# 8,192-token limit after 5 minutes at 25 tokens a second, and Ollama, unable to parse the
# cut-off call, answered 500. It happened three times in one run.
CUT_OFF_NOTE = (
    "[Your last response failed with a server error. Most likely it was cut off at your "
    "{limit:,}-token output limit while you were writing one big tool call, such as a whole "
    "file at once, and the server couldn't read the incomplete call. Keep every tool call "
    "well under that limit: write a big file in parts (write_file with the first part, then "
    "write_file with append=true for each further part, a few hundred lines at a time), or "
    "split the code into smaller modules. Then carry on with the task.]")


# Seen 2026-11-19: llama-server answered "invalid tool call arguments ... unexpected end of
# JSON input" 31 seconds into a request, some 750 tokens in, nowhere near the 16,384-token
# limit. The cut-off note then told the model to write in small parts, which only made it
# split files and re-read them. A malformed call needs a different note.
MALFORMED_NOTE = (
    "[Your last response failed with a server error: the server couldn't read the arguments "
    "of your {tool} call. It was about {tokens:,} tokens long, well under your {limit:,}-token "
    "output limit, so it wasn't cut off: its JSON was malformed. Make the same step again "
    "with valid arguments: escape quotes, backslashes and newlines inside strings, and "
    "avoid deeply nested quoting in shell commands (write a script with write_file and run "
    "it instead). Don't split your work into smaller pieces because of this. Then carry on "
    "with the task.]")

# Seen 2026-11-19 and 20: all four unreadable calls were run_shell commands with code inside
# (python - <<EOF, cat > file <<EOF), while far bigger write_file and run_python calls never
# failed. After a second one, say so plainly.
SHELL_CODE_NOTE = (
    " [This is the {nth} time a tool call of yours couldn't be read. Don't put code or file "
    "contents in shell commands at all (no heredocs, no long quoted strings): write files with "
    "write_file, run Python with run_python, and keep run_shell to short commands.]")
# Retries on the same model before the fallback takes over. A malformed call is a slip that
# costs seconds to minutes to redo, and switching models throws away the local model's run;
# a cut-off one usually happens again, so it gets one.
MAX_MALFORMED_RETRIES = 3
MAX_CUT_OFF_RETRIES = 1
_BAD_CALL_TOOL = re.compile(r'tool call arguments for "([^"]+)"')


def unreadable_tool(e: BaseException) -> str:
    """The tool whose call the model server couldn't read, when its error names it."""
    err = _find_exc(e, ModelHTTPError)
    m = _BAD_CALL_TOOL.search(str(getattr(err, "body", "") or err or ""))
    return m.group(1) if m else ""

UNCLEAR_NOTE = (
    "[Your last response failed with a server error: the server couldn't read your tool "
    "call. Either it was cut off at your {limit:,}-token output limit or its JSON was "
    "malformed. If you were writing a big file in one call, write a big file in parts "
    "(write_file with the first part, then write_file with append=true for each further "
    "part). Otherwise make the same step again with valid arguments: escape quotes, "
    "backslashes and newlines inside strings. Then carry on with the task.]")

CUT_OFF_SHARE = 0.6  # of the output limit: an estimate at least this big counts as a cut-off


class RequestClock:
    """Times a run's model requests, to estimate how much a failed request had written.

    A server error carries no token count, so the estimate is the time the request ran
    times the fastest output rate seen in this run. The rate counts each response's
    output tokens over the time from its request to the next one, tool calls included,
    so it errs low; CUT_OFF_SHARE leaves room for that."""

    MIN_SAMPLE_TOKENS = 300  # shorter responses say more about latency than speed

    def __init__(self) -> None:
        self.sent: float | None = None
        self.responses = 0
        self.rates: list[float] = []

    def mark(self, messages: list) -> None:
        """Called as each request is about to go out, with the history it carries."""
        now = time.monotonic()
        responses = [m for m in messages if isinstance(m, ModelResponse)]
        if self.sent is not None and len(responses) > self.responses:
            out = getattr(getattr(responses[-1], "usage", None), "output_tokens", 0) or 0
            took = now - self.sent
            if out >= self.MIN_SAMPLE_TOKENS and took > 0:
                self.rates.append(out / took)
        self.responses = len(responses)
        self.sent = now

    def tokens_in_flight(self) -> int | None:
        """About how many tokens the latest request wrote before it ended, if known."""
        if self.sent is None or not self.rates:
            return None
        return int((time.monotonic() - self.sent) * max(self.rates))


def server_error_cause(estimate: int | None, limit: int) -> str:
    """'cut_off', 'malformed' or 'unclear': why a model's server error most likely came."""
    if estimate is None or limit <= 0:
        return "unclear"
    return "cut_off" if estimate >= limit * CUT_OFF_SHARE else "malformed"


# Seen 2026-11-19: the fallback had a working, tested game 40 requests in, kept polishing
# with one small edit per request, and at request 150 the run ended as an error: no reply,
# no files sent. Warn the model while it can still finish, and if it runs out anyway, give
# it a few requests to hand over what it has.
BUDGET_MARK = "[Request budget:"
BUDGET_NOTE = (
    BUDGET_MARK + " this run stops after {left} more model requests. Stop adding features or "
    "polishing now. Use what's left to make sure the work runs and its tests pass, send the "
    "user the files they need (several send calls in one response), and reply with what's "
    "done, how to use it and what's still open. Put independent tool calls in one response.]")
# With a fallback still to come. Seen 2026-12-19: a local model had finished its step and was
# checking it again when its requests ran out, so a cloud model was called in to say it was done.
HANDOVER_NOTE = (
    BUDGET_MARK + " this run stops after {left} more model requests, and then another model takes "
    "over. Stop adding features, polishing or checking again what already works. If the task is "
    "done, or will be with what's left, make sure the work runs and its tests pass, send any files "
    "the user needs, and hand in your result now. If it won't be, leave the files in a working "
    "state and call `escalate` with what's done and what's still to do.]")
WRAP_UP_REQUESTS = 6
WRAP_UP_NOTE = (
    "[You have used this run's model requests, so the work stops here. Don't change any "
    "files now. Send the user the files they need with send_from_workbench (all in one "
    "response), then reply with what's done, how to run it, whether the last test run "
    "passed, and what's still open, so they can ask you to carry on.]")


def budget_warning_at(limit: int) -> int:
    """How many requests before the limit the run is told to wrap up: 10 of 150, 5 of 50."""
    return max(3, min(10, limit // 10))


def with_budget_note(messages: list, requests_done: int, limit: int, text: str = BUDGET_NOTE) -> list:
    """Add the wrap-up note to the request about to go out, once, near the limit."""
    left = limit - requests_done
    if left > budget_warning_at(limit) or not messages or not isinstance(messages[-1], ModelRequest):
        return messages
    if any(isinstance(p, UserPromptPart) and isinstance(p.content, str) and p.content.startswith(BUDGET_MARK)
           for m in messages if isinstance(m, ModelRequest) for p in m.parts):
        return messages
    return add_note(messages, text.format(left=left))


def add_note(messages: list, text: str) -> list:
    """The messages with a note to the model in the request about to go out."""
    if not messages or not isinstance(messages[-1], ModelRequest):
        return messages
    last = messages[-1]
    return [*messages[:-1], dataclasses.replace(last, parts=[*last.parts, UserPromptPart(text)])]


SCRIPT_RULES = """Scripts with tools: when a job takes many tool calls (check each of 40 VMs, gather
and summarise), write one Python script and run it with `run_with_tools` instead of calling
the tools one by one. In it, `tools.<tool_name>(...)` calls your tool-server tools by the
names and arguments you already know; a failed or denied call raises `tools.ToolError`.
Only what the script prints (and `tools.result(...)`) comes back to you, so print a short
summary, not the raw results. Approvals still apply to every call it makes."""
SCRIPT_POLL_WAIT = 10  # seconds one poll of the workbench may wait for the script
# While a script's tool call is in progress (an approval card can wait 30 minutes), tell the
# workbench every so often, or it takes the script for abandoned and kills it.
SCRIPT_KEEPALIVE_S = 30.0


def script_value(value: Any) -> Any:
    """A tool's result as plain JSON for a script."""
    if isinstance(value, ToolReturn):
        value = value.return_value
    if isinstance(value, BinaryContent):
        return f"[binary content: {value.media_type}, {len(value.data)} bytes]"
    try:
        return _json_safe(value)
    except Exception:
        return str(value)


def script_result(step: dict) -> dict:
    """What run_with_tools hands the model: the output, and only what's worth knowing."""
    out: dict[str, Any] = {"exit_code": step.get("exit_code"), "stdout": step.get("stdout", ""),
                           "tool_calls": step.get("tool_calls", 0), "seconds": step.get("seconds")}
    for k in ("stderr", "result", "stopped"):
        if step.get(k) not in (None, ""):
            out[k] = step[k]
    if step.get("timed_out"):
        out["timed_out"] = True
    return out


DESKTOP_BUSY = ("This desktop is shared and {agent} is still using it, so it isn't free yet. "
                "Do not retry now. Report that the shared desktop is busy, or ask whoever you "
                "report to to try again later.")
DESKTOP_PAUSED = ("The user has taken control of this desktop, so desktop tools are paused. "
                  "Do not retry. Report that you are waiting for the user to hand the desktop "
                  "back; you will be woken when they do.")


def as_work_result(output: Any) -> WorkResult:
    """A delegated agent's output as a WorkResult (it may have answered in plain text)."""
    if isinstance(output, WorkResult):
        return output
    text = str(output).strip()
    if not text:
        return WorkResult(status="failed", summary="Finished without reporting anything.")
    return WorkResult(status="done", summary=text)


# Older tool results beyond these limits are shortened before each model call, so a long
# research run (searches, pages) doesn't overflow a local model's context window.
KEEP_RECENT_TOOL_RESULTS = 3
TRIM_TOOL_RESULT_TO = 1200
TRIM_WHEN_OVER_CHARS = 40_000


SHORTEN_CALL_ARG_OVER = 2000  # characters in one argument of an old tool call
MAX_KEEP_RECENT_TOOL_RESULTS = 12


def tool_result_limits(window: int | None) -> tuple[int, int]:
    """How many of the latest tool results to keep whole, and how many characters of tool
    results a run may hold before older ones are shortened, for a model's context window.

    The fixed 3 results and 40,000 characters suit an 8k-16k local model, but they also
    applied to a 400k fallback: seen 2026-11-19, a coding run read a 600-line file in
    chunks, lost the first chunks to the trim before it had read the last, and spent 150
    requests re-reading the same lines. Results now scale with the window (one kept whole
    per 4k tokens, up to 12; trimming starts at 40% of the window); without a known window
    the old limits stand. The window-fitting trim in context.make_trimmer still applies."""
    if not window or window <= 0:
        return KEEP_RECENT_TOOL_RESULTS, TRIM_WHEN_OVER_CHARS
    keep = max(KEEP_RECENT_TOOL_RESULTS, min(MAX_KEEP_RECENT_TOOL_RESULTS, int(window) // 4000))
    over = max(TRIM_WHEN_OVER_CHARS, int(window * 3.5 * 0.4))
    return keep, over


def shorten_old_tool_calls(messages: list[ModelMessage], keep: int = KEEP_RECENT_TOOL_RESULTS,
                           limit: int = SHORTEN_CALL_ARG_OVER) -> list[ModelMessage]:
    """Shorten long arguments of all but the latest few tool calls.

    A coding agent's write_file call carries the whole file, and every rewrite stays in
    the history: a few rewrites of a 20k-character file fill a 32k window by themselves.
    Over the window, Ollama drops the oldest messages, the user's request with them, and
    Qwen's chat template then fails with 'No user query found in messages'. Those calls
    have already run, so the file is on disk and the model can read it back.
    """
    calls = [(i, j) for i, m in enumerate(messages) if isinstance(m, ModelResponse)
             for j, p in enumerate(m.parts) if isinstance(p, ToolCallPart)]
    out = list(messages)
    for i, j in (calls[:-keep] if keep else calls):
        p = out[i].parts[j]
        args = p.args
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                continue
        if not isinstance(args, dict):
            continue
        short = {k: (v[:200] + f"… [{len(v):,} characters omitted to save space; this call already "
                               "ran, so read the result back with a tool if you need it]")
                 if isinstance(v, str) and len(v) > limit else v
                 for k, v in args.items()}
        if short != args:
            parts = list(out[i].parts)
            parts[j] = dataclasses.replace(p, args=short)
            out[i] = dataclasses.replace(out[i], parts=parts)
    return out


def trim_old_tool_results(messages: list[ModelMessage], window: int | None = None,
                          keep=None) -> list[ModelMessage]:
    """PydanticAI history processor: shorten all but the latest few large tool results,
    and the long arguments of all but the latest few tool calls. How few depends on the
    model's context window: see tool_result_limits. `keep`: see context.keeper."""
    keep_recent, trim_over = tool_result_limits(window)
    messages = shorten_old_tool_calls(messages, keep=keep_recent)
    def size(c: Any) -> int:
        return len(c) if isinstance(c, str) else len(json.dumps(c, default=str))

    returns = [(i, j) for i, m in enumerate(messages) if isinstance(m, ModelRequest)
               for j, p in enumerate(m.parts) if isinstance(p, ToolReturnPart)]
    total = sum(size(messages[i].parts[j].content) for i, j in returns)
    if total <= trim_over:
        return messages
    old = returns[:-keep_recent] if keep_recent else returns
    by_msg: dict[int, list[int]] = {}
    for i, j in old:
        by_msg.setdefault(i, []).append(j)
    out = list(messages)
    for i, parts_idx in by_msg.items():
        parts = list(out[i].parts)
        for j in parts_idx:
            p = parts[j]
            text = p.content if isinstance(p.content, str) else json.dumps(p.content, default=str)
            if len(text) > TRIM_TOOL_RESULT_TO + 200:  # with its note, a shortened one is longer than the limit
                parts[j] = dataclasses.replace(p, content=context.shortened(
                    p, text, TRIM_TOOL_RESULT_TO, keep,
                    "… [shortened from {n} characters to save space; call the tool "
                    "again if you need the rest]"))
        out[i] = dataclasses.replace(out[i], parts=parts)
    return out


class SteerError(ValueError):
    """Why a message can't go to a task."""


def attributed(name: str, result: dict, pronouns: str = "", *, posted: bool = False,
               notes: str = "", steered: str = "") -> dict:
    """A delegate's result, labelled so the delegator relays it as theirs, not its own.
    `posted`: the delegate already posted it in the huddle under its own name. `notes`:
    where its scratch-pad notes are (app/scratchpad.py). `steered`: what you told it directly
    while it worked (steering.told)."""
    refer = f" Refer to {name} as {pronouns.strip()}." if pronouns.strip() else ""
    extra = {**({"notes": notes} if notes else {}), **({"user_said": steered} if steered else {})}
    if posted:
        return {"from": name, **result, **extra, "note": huddles.posted_note(name) + refer}
    return {"from": name, **result, **extra,
            "note": f"This is {name}'s report to you, not your own work. Tell whoever asked "
                    f"you that you delegated this to {name} and what {name} reported.{refer}"}


def keeps_files(agent: AgentDef) -> bool:
    """Whether the agent has a workbench, so it can make and keep files. A desktop alone only
    downloads; lab tools and package servers don't make files either. The workbench settings
    (launch check, scripts with tools) count only while it has one: the agent's page hides
    them otherwise, so they mustn't go on working unseen."""
    with db.session() as s:
        kinds = resources.kinds(s)
    return any(resources.is_workbench(srv, kinds) for srv in agent_tool_servers(agent))


def files_note(agent: AgentDef) -> str:
    """What a delegator or planner needs to know about an agent and files. Seen 2026-12-14: a
    supervisor's plan asked a researcher with no workbench to compile two .md files in its
    workbench; it couldn't, so both steps came back partial though the research was done."""
    return ("has a workbench: can make files" if keeps_files(agent)
            else "no workbench: can't make files, ask for findings in its result")


def team_roster(agent: AgentDef) -> str:
    team = allowed_delegates(agent)
    if not team:
        return ""
    lines = [f"- {t.name}: {t.description or '(no description)'}"
             + (f" (pronouns: {t.pronouns.strip()})" if t.pronouns.strip() else "")
             + f" [{files_note(t)}]" for t in team]
    return GENERIC_RULES + "\nTeam members you can delegate to:\n" + "\n".join(lines)


SUBAGENT_SELF_RULES = """\
You are a temporary sub-agent, created by another agent for this one task. Do just this
task with the tools you have, then return your WorkResult. You can't delegate or create
sub-agents. Report only what you actually found."""


def subagent_rules(agent: AgentDef, mode: SubagentMode) -> str:
    """How this agent may use sub-agents, with its current options and limits."""
    lim = subagents.limits_of(agent)
    models = ", ".join(m["label"] for m in subagents.model_options(agent, lim)) or "(none set)"
    tools = ", ".join(t.name for t in subagents.tool_options(agent, lim)) or "none"
    team = ", ".join(a.name for a in subagents.defined_agents(agent.id)) or "nobody else"
    head = ("""Sub-agents:
- You may create temporary sub-agents with `spawn_subagent` for parts of your task that
  can run separately (e.g. reading several sources in parallel). Each gets one
  self-contained task and retires when it reports back.""" if mode == SubagentMode.allowed else
            """Sub-agents (need the user's approval):
- If part of your task really needs extra hands, call `request_subagents` explaining which
  sub-agents you want, why, why none of the existing agents fits, and roughly how long
  each needs. The user approves or denies it; you'll be told. Only after approval can you
  use `spawn_subagent`, within what was approved. Don't ask for routine work you can do
  yourself.""")
    limits = (f"Limits: {lim['concurrent']} at once, {lim['per_task']} per task, {lim['per_day']} per day, "
              f"{lim['max_minutes']} minutes and {lim['max_requests']} model requests each."
              if mode == SubagentMode.allowed else
              "Limits: whatever the user approves (shown in the approval).")
    return f"""{head}
- Never create a sub-agent for work an existing agent is defined for: delegate to them
  instead. Existing agents: {team}. Requests that duplicate one are refused.
- Models for sub-agents: {models}. Tool servers they can have: {tools}.
- {limits}
- You are accountable for sub-agents' work: check it, and tell whoever asked you that you
  used a sub-agent and what it found. Never present made-up results."""


class PlannedSubagent(BaseModel):
    """One sub-agent in a request_subagents request."""

    role: str = Field(description="Short role name, e.g. 'Feed reader'")
    purpose: str = Field(description="What it will do and what it returns")
    model: str | None = Field(default=None, description="One of the listed models (default: the first)")
    tools: list[str] | None = Field(default=None, description="Tool server names it needs (default: all you may give)")
    est_minutes: int = Field(default=10, description="Your estimate of how long it needs, in minutes")


SKILL_INTRO = """Skills (written-down know-how from earlier work):
- If one of the skills listed with the user's message fits the task, call `load_skill` with its name and
  follow it: it gives the steps and the pitfalls. `list_skills` searches all of them.
- Skills don't give you permissions: tool approvals still apply."""


APPROVAL_NOTE = """Approvals: the user may require approval for some tool calls. Such a call
waits for the user's decision. If a call comes back denied or not approved, don't try to
get around it (no other tool or wording for the same thing): adapt, or report that it
needs the user's approval. If a tool is blocked, it isn't available to you."""


class Refusal(str):
    """A tool call that didn't run: blocked, denied or not approved in time. To the model
    it is the same text as before; a script (run_with_tools) gets it as an error."""


@dataclass
class ApprovalToolset(WrapperToolset):
    """Applies the server's approval rules to each call: allow, ask the user, or block."""

    rt: Any = None
    server_id: str = ""
    server_name: str = ""
    rules: dict[str, str] | None = None
    read_only: bool = False  # you marked the whole server read-only

    eval_live: dict[str, bool] | None = None

    async def call_tool(self, name, tool_args, ctx: RunContext[RunDeps], tool):
        metadata = (getattr(tool, "tool_def", None) and tool.tool_def.metadata) or {}
        meta = metadata.get("meta")
        annotations = metadata.get("annotations") or {}
        read_only = self.read_only or bool(annotations.get("readOnlyHint"))
        mode = approvals.mode_for(self.rules, name, meta, read_only)
        if ctx.deps.replay is not None:  # a test run: only Allow + safe-in-tests tools run for real
            live = (self.eval_live or {}).get(name, read_only)
            if mode != "allow" or not live or not ctx.deps.replay.live_allowed:
                return ctx.deps.replay.not_available(name, tool_args, mode, live)
            ctx.deps.replay.went_live(name)
            return await super().call_tool(name, tool_args, ctx, tool)
        d = ctx.deps
        log_row = {"agent_id": d.agent_id, "job_id": d.job_id, "thread_id": d.thread_id,
                   "agent_name": (audit.actor.get().get("name") or "")
                   if audit.actor.get().get("id") == d.agent_id else "",
                   "server_id": self.server_id, "server_name": self.server_name, "tool": name,
                   "mode": mode, "mode_source": audit.mode_source(self.rules, name, meta),
                   "read_only": read_only, "cautious": bool(d.cautious), "args": tool_args,
                   "destructive": (bool(annotations["destructiveHint"])
                                   if annotations.get("destructiveHint") is not None else None)}
        if mode == "block":
            await audit.tool_call(**log_row, outcome="blocked")
            return Refusal(f"Not allowed: the user has blocked {name} on {self.server_name}. "
                           "Don't try to do the same thing another way; say what you needed it for.")
        reason = ""
        if mode == "allow" and d.cautious and not read_only:
            mode = "ask"
            reason = ("This work was started by an outside event (a webhook or MQTT message), so tools "
                      "that can change things ask first.")
        if mode == "ask" and not approvals.remembered(d.agent_id, d.thread_id, self.server_id, name):
            log_row["asked"] = True
            decision = await self.rt.ask_approval(d, self.server_id, self.server_name,
                                                  name, tool_args, reason=reason)
            if decision["status"] != "approved":
                await audit.tool_call(**log_row, outcome=decision["status"])
                return Refusal(decision["message"])
        # Send now doesn't cut off a call that may be changing something (app/interrupt.py).
        safe_to_cut = read_only or (meta or {}).get(interrupt.META_KEY) == "ok"
        try:
            with interrupt.finishes(safe_to_cut):
                result = await super().call_tool(name, tool_args, ctx, tool)
        except Exception:
            await audit.tool_call(**log_row, outcome="error")
            raise
        await audit.tool_call(**log_row, outcome="ran")
        return result


@dataclass
class ObservedToolset(WrapperToolset):
    """Publishes every tool call and result to the conversation's live event stream."""

    agent_name: str = ""
    broker: Broker | None = None
    desktop_server_id: str | None = None
    # A shared desktop resource: one conversation at a time (app/resources.py).
    lease_resource_id: str | None = None
    source: str = "internal"  # internal (Agent HQ's own tools) | mcp (your tool servers)
    progress: Any = None  # this run's takestock.Progress

    async def call_tool(self, name, tool_args, ctx: RunContext[RunDeps], tool):
        d = ctx.deps
        if d.replay is not None:
            inner = super().call_tool
            return await d.replay.call(name, tool_args, self.source,
                                       lambda: inner(name, tool_args, ctx, tool))
        if self.desktop_server_id and await self.broker.user_has_control(self.desktop_server_id):
            await self.broker.mark_blocked(self.desktop_server_id,
                                           {"agent_id": d.agent_id, "thread_id": d.thread_id})
            await self.broker.publish(d.thread_id, "tool_result", agent=self.agent_name,
                                      agent_id=d.agent_id, tool=name, depth=d.depth,
                                      error="paused: you have control of this desktop")
            return DESKTOP_PAUSED
        if self.lease_resource_id:
            busy = await self._take_desktop(d)
            if busy:
                await self.broker.publish(d.thread_id, "tool_result", agent=self.agent_name,
                                          agent_id=d.agent_id, tool=name, depth=d.depth,
                                          error=f"shared desktop busy: {busy.get('agent')} is using it")
                return DESKTOP_BUSY.format(agent=busy.get("agent") or "another agent")
        await self.broker.publish(d.thread_id, "tool_call", agent=self.agent_name,
                                  agent_id=d.agent_id, tool=name, args=redact.value(tool_args),
                                  depth=d.depth)
        step = {"tool": name, "args": _brief(redact.value(tool_args)), "args_full": tool_args}
        d.trace.append(step)
        timed = await activity.tool_started(self.broker.r, agent_id=d.agent_id, job_id=d.job_id,
                                            tool=name)
        # Your tool servers' calls decide for themselves, past the approval (ApprovalToolset).
        safe_to_cut = self.source == "mcp" or name in interrupt.CUTTABLE_TOOLS
        try:
            with interrupt.finishes(safe_to_cut):
                result = await super().call_tool(name, tool_args, ctx, tool)
        except BaseException as e:
            await activity.tool_finished(self.broker.r, agent_id=d.agent_id, agent=self.agent_name,
                                         job_id=d.job_id, tool=name, started=timed,
                                         error=str(e) or type(e).__name__)
            if isinstance(e, Exception):
                step["error"] = _brief(str(e), 2000)
                await self.broker.publish(d.thread_id, "tool_result", agent=self.agent_name,
                                          agent_id=d.agent_id, tool=name, error=str(e), depth=d.depth)
            raise
        await activity.tool_finished(self.broker.r, agent_id=d.agent_id, agent=self.agent_name,
                                     job_id=d.job_id, tool=name, started=timed,
                                     error=str(result)[:200] if isinstance(result, Refusal) else None)
        if (name in SEES or "screenshot" in name) and not isinstance(result, Refusal):
            d.looked = True
        if self.progress is not None and not isinstance(result, Refusal):
            self.progress.did(name, getattr(getattr(tool, "tool_def", None), "metadata", None), tool_args)
        with contextlib.suppress(Exception):  # bookkeeping: never fail a call over it
            if not isinstance(result, Refusal):
                opened.add(d.opened, opened.from_call(name, tool_args, result))
                if settings.check_replies:
                    reply_check.keep(d.read, name, tool_args, result)
        step["result"] = _brief(result)
        step["result_full"] = _brief(result, 8000)
        await self.broker.publish(d.thread_id, "tool_result", agent=self.agent_name,
                                  agent_id=d.agent_id, tool=name, preview=redact.text(str(result)[:500]),
                                  depth=d.depth)
        return result


    async def _take_desktop(self, d: RunDeps) -> dict | None:
        """Wait for the shared desktop; None once it's this conversation's, else who has it."""
        from . import resources

        async def waiting(cur: dict) -> None:
            await self.broker.publish(d.thread_id, "desktop_wait", agent=self.agent_name,
                                      agent_id=d.agent_id, depth=d.depth,
                                      holder=cur.get("agent"), resource_id=self.lease_resource_id)

        return await resources.acquire_lease(self.broker.r, self.lease_resource_id,
                                             thread_id=d.thread_id, job_id=d.job_id,
                                             agent=self.agent_name, on_wait=waiting)


# --------------------------------------------------------------------------- runtime


class TurnState(TypedDict, total=False):
    thread_id: str  # the conversation (the checkpoint key differs for huddle members)
    agent_id: str
    prompt: str
    attachments: list[str]
    job_id: str
    history: list[dict]
    reply: str


class Runtime:
    """Shared by the API process (which only enqueues) and workers (which execute).

    Pass a LangGraph checkpointer in processes that run turns (workers).
    """

    def __init__(self, broker: Broker, checkpointer=None) -> None:
        self.broker = broker
        slots.use(broker.r)  # provider slots are leases in this process's Valkey
        resources.use(broker.r)  # runs wait while Agent HQ recreates a container they use
        self._notices: set[asyncio.Task] = set()  # being sent alongside the work they're about
        # Huddles with a router (app/huddle_router.py): your messages are handed out one at a
        # time per conversation, so a quick second one can't overtake one being routed.
        self._handing_out: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._stopped_at: dict[str, float] = {}  # Stop pressed while one was being routed
        self._speakers: dict[str, spoken.Speaker] = {}  # of the turns in voice mode running here
        self.graph = None
        if checkpointer is not None:
            g = StateGraph(TurnState)
            g.add_node("run_agent", self._node_run_agent)
            g.add_edge(START, "run_agent")
            g.add_edge("run_agent", END)
            # The checkpointer persists each thread's model-level history (tool calls included).
            self.graph = g.compile(checkpointer=checkpointer)

    # ------------------------------------------------------------ transcript

    async def save_message(self, thread_id: str, role: Role, content: str,
                           agent_id: str | None = None, **meta: Any) -> Message:
        m = Message(thread_id=thread_id, role=role, content=content, agent_id=agent_id, meta=meta)
        with db.session() as s:
            s.add(m)
            if role in (Role.user, Role.agent):  # the sidebar's "last updated"
                t = s.get(Thread, thread_id)
                if t is not None:
                    t.updated_at = m.created_at
                    s.add(t)
            s.commit()
            s.refresh(m)
        await self.broker.publish(thread_id, "message", message=json.loads(m.model_dump_json()))
        return m

    async def update_message(self, message_id: str, *, content: str | None = None,
                             **meta: Any) -> Message | None:
        """Change a message in place (e.g. a delegation going from working to done)."""
        with db.session() as s:
            m = s.get(Message, message_id)
            if m is None:
                return None
            if content is not None:
                m.content = content
            m.meta = {**(m.meta or {}), **meta}  # reassign so the JSON column is saved
            s.add(m)
            s.commit()
            s.refresh(m)
        await self.broker.publish(m.thread_id, "message_updated", message=json.loads(m.model_dump_json()))
        return m

    # ------------------------------------------------------------ enqueueing

    async def enqueue_turn(self, thread_id: str, prompt: str, *, from_user: bool = True,
                           event_text: str | None = None, attachments: list[str] | None = None,
                           agent_id: str | None = None, steer: bool = False, now: bool = False,
                           reply_to: str | None = None, **meta: Any) -> Job:
        """Queue one turn of a conversation; returns the first job (see enqueue_turns)."""
        jobs = await self.enqueue_turns(thread_id, prompt, from_user=from_user,
                                        event_text=event_text, attachments=attachments,
                                        agent_id=agent_id, steer=steer, now=now, reply_to=reply_to, **meta)
        return jobs[0]

    async def enqueue_turns(self, thread_id: str, prompt: str, *, from_user: bool = True,
                            event_text: str | None = None, attachments: list[str] | None = None,
                            agent_id: str | None = None, steer: bool = False, now: bool = False,
                            reply_to: str | None = None, **meta: Any) -> list[Job]:
        """Queue a turn of a conversation.

        Your message goes to the agents it @mentions (agents not in the conversation yet
        join it, making it a huddle), else to the lead (app/huddles.py). Several mentions
        answer one after another: this queues the first, and each finished turn queues the
        next (meta["then"]), so every agent sees the replies before its own. Turns that
        aren't from you (reports, decisions, events) go to `agent_id` if it's in the
        conversation, else to the lead.

        `steer`: if the one agent your message goes to is already working on a turn here,
        give it the message at its next action instead of queueing a turn behind that one
        (app/steering.py). Returns the running job then. With `now` as well, what it's doing
        is interrupted for it (app/interrupt.py).

        `reply_to`: the agent's message yours answers, in a huddle. It goes to that agent
        unless it mentions someone, without asking a router.

        `attachments`: IDs of files you uploaded to this conversation for this message.
        Returns the queued job (a list, for the API; only the first is queued now).

        In a huddle with a router, a model may have to pick who answers first. Your message
        is saved (and shown) before that.
        """
        with db.session() as s:
            thread = s.get(Thread, thread_id)
        if thread is None:
            raise LookupError(f"thread {thread_id} not found")
        args: dict[str, Any] = {"from_user": from_user, "event_text": event_text,
                                "attachments": attachments, "agent_id": agent_id,
                                "steer": steer, "now": now, "reply_to": reply_to}
        if not (from_user and huddles.routed(thread)):
            return await self._hand_out(thread_id, prompt, meta, **args)
        sent = time.monotonic()
        files = att.in_thread(thread_id, attachments or [])
        replied = huddles.replied_to(thread, reply_to)
        saved = await self.save_message(
            thread_id, Role.user, prompt,
            **({"attachments": [att.summary(a) for a in files]} if files else {}),
            **({"reply_to": huddles.reply_ref(replied)} if replied else {}))
        if files:
            att.link([a.id for a in files], saved.id)

        async def in_order() -> list[Job]:
            lock = self._handing_out.get(thread_id)
            if lock is None:
                lock = self._handing_out[thread_id] = asyncio.Lock()
            async with lock:
                jobs = await self._hand_out(thread_id, prompt, meta, saved=saved, **args)
                if self._stopped_at.get(thread_id, 0) > sent:  # you pressed Stop meanwhile
                    await self._stop_work(thread_id)
                return jobs

        # The message is already in the chat, so see it through even if the caller goes away.
        task = asyncio.create_task(in_order())
        self._notices.add(task)
        task.add_done_callback(self._notices.discard)
        return await asyncio.shield(task)

    async def answer_progress(self, thread_id: str, text: str) -> Job | None:
        """You asked by voice how it's going while an agent works: say where it is, from the
        records (app/spoken_updates.py). The work isn't interrupted, and the agent doesn't get
        the question. None: it asks something else, or nobody is working, so it's a message.

        "Yes" while an approval waits isn't one: it's answered with where to give it."""
        if ((row := spoken_updates.waiting(thread_id)) is not None and spoken_updates.decides(
                text, [row.agent_name, *(agent.name for _, agent in spoken_updates.turns(thread_id))])):
            job = load_job(row.job_id) if row.job_id else None
            if job is not None:
                agent = load_agent(row.agent_id)
                answer = "I can't take that by voice. Use the card in the chat to approve or deny it."
                await self.save_message(thread_id, Role.user, text)
                await self.save_message(thread_id, Role.agent, answer, agent_id=agent.id, kind="progress", voice=True)
                await spoken_updates.send(self.broker, job, agent, answer, answer=True)
                return job
        running = [(job, agent) for job, agent in spoken_updates.turns(thread_id)
                   if not await self._stop_pending(job.id)]
        if not running:
            return None
        seen = [(job, agent, await spoken_updates.look(self.broker.r, job)) for job, agent in running]
        names = {n for _, agent, p in seen
                 for n in (agent.name, *(d.name for d in p.others), *(name for _, name, _ in p.done)) if n}
        if not spoken_updates.asks(text, names):
            return None
        # "How's it going, Scarlett?" in a huddle where several are at work: she answers.
        asked = huddles.spoken_to(text, [agent for _, agent, _ in seen])[0]
        seen = [x for x in seen if x[1].id in asked] or seen
        await self.save_message(thread_id, Role.user, text)
        for job, agent, p in seen:
            answer = p.say(long=True)
            await self.save_message(thread_id, Role.agent, answer, agent_id=agent.id, kind="progress", voice=True)
            await spoken_updates.send(self.broker, job, agent, answer, answer=True)
        return seen[0][0]

    async def _route(self, thread: Thread, prompt: str, files: list, message_id: str) -> str:
        """Who answers your message in a huddle with a router, when it mentions nobody."""
        working = []
        for aid in huddles.members(thread):
            job = steering.running_turn(thread.id, aid)
            if job is not None and not await self._stop_pending(job.id):
                working.append(aid)
        if len(working) == 1:  # it's most likely about that: no need to ask, or to wait
            return working[0]
        picked = await huddle_router.pick(thread, prompt, files=[a.name for a in files],
                                          exclude_message_id=message_id, redis=self.broker.r)
        with db.session() as s:  # someone may have left, or the lead changed, meanwhile
            thread = s.get(Thread, thread.id) or thread
        if not huddles.is_member(thread, picked.agent_id):
            return huddles.lead(thread)
        if picked.note:
            await self.save_message(thread.id, Role.event, picked.note, agent_id=picked.agent_id,
                                    kind="huddle_routed")
        return picked.agent_id

    async def _hand_out(self, thread_id: str, prompt: str, meta: dict[str, Any], *, from_user: bool,
                        event_text: str | None, attachments: list[str] | None, agent_id: str | None,
                        steer: bool, now: bool, reply_to: str | None = None,
                        saved: Message | None = None) -> list[Job]:
        """enqueue_turns: work out who gets the message and queue or steer it. `saved`: your
        message, when it's already in the chat (a huddle with a router)."""
        with db.session() as s:
            thread = s.get(Thread, thread_id)
        if thread is None:
            raise LookupError(f"thread {thread_id} not found")
        targets: list[str] = []
        broadcast = False
        over = meta.pop("over", None)  # voice mode: the agent you talked over
        aloud = bool(from_user and meta.get("voice") and thread.huddle)
        named: list[str] = []
        if aloud:  # there's no @ in speech
            here = [a for a in huddles.candidates() if huddles.is_member(thread, a.id)]
            named, broadcast = huddles.spoken_to(prompt, here)
            if not named and not broadcast:
                others = [a for a in huddles.candidates() if not huddles.is_member(thread, a.id)]
                named = huddles.spoken_to(prompt, others, sure=True)[0]
            if not named and not broadcast:
                stays = over if huddles.is_member(thread, over) else (
                    None if huddles.routed(thread) else huddles.talking_with(thread))
                named = [stays] if stays else []
            if broadcast:
                targets = list(huddles.members(thread))
        if from_user and thread.huddle and huddles.everyone(prompt):
            # @huddle: every member answers, all at once (one turn each, not chained).
            broadcast = True
            targets = list(huddles.members(thread))
        if from_user:
            for aid in ([] if broadcast else dict.fromkeys([*huddles.mentions(prompt), *named])):
                try:
                    thread, joined = huddles.add_member(thread_id, aid)
                except huddles.HuddleError:
                    continue
                if joined:
                    await self.member_joined(thread, aid)
                targets.append(aid)
        elif huddles.is_member(thread, agent_id):
            targets = [agent_id]
        files = att.in_thread(thread_id, attachments or [])
        replied = huddles.replied_to(thread, reply_to) if from_user else None
        away = ""  # who you replied to, if they can't answer here any more
        if replied is not None and not targets:
            if huddles.is_member(thread, replied.agent_id) and any(
                    a.id == replied.agent_id for a in huddles.candidates()):
                targets = [replied.agent_id]
            else:
                away = huddles.reply_ref(replied)["agent"]
        if not targets:
            targets = [await self._route(thread, prompt, files, saved.id)
                       if saved is not None and huddles.routed(thread) else huddles.lead(thread)]
        owner = load_agent(targets[0])
        running = None
        if from_user and steer and not broadcast and len(targets) == 1:
            running = steering.running_turn(thread_id, owner.id)
            if running is not None and await self._stop_pending(running.id):
                running = None  # you pressed Stop: this is for after it
        if from_user:
            if running is None:  # mid-request it's about the work in progress, not the last reply
                learning.user_said(thread_id, prompt, replied)  # a correction? the last job gets a look
            extra = {"attachments": [att.summary(a) for a in files]} if files else {}
            if aloud and named:
                extra["spoken_to"] = named
            if replied is not None:
                extra["reply_to"] = huddles.reply_ref(replied)
                meta = {**meta, "reply_to": replied.id}
            if running is not None:
                extra["steer"] = {"status": steering.WAITING, "job_id": running.id, "agent": owner.name,
                                  "now": now}
            if saved is None:
                msg = await self.save_message(thread_id, Role.user, prompt, **extra)
            else:
                msg = saved
                if later := {k: extra[k] for k in ("steer", "spoken_to") if k in extra}:
                    await self.update_message(saved.id, **later)
            meta = {**meta, "message_id": msg.id}
            if files and saved is None:
                att.link([a.id for a in files], msg.id)
            if away:
                await self.save_message(
                    thread_id, Role.event, f"You replied to {away}, who isn't available in this huddle "
                    f"any more, so {owner.name} gets your message.", agent_id=owner.id, kind="reply_moved")
        elif event_text:
            await self.save_message(thread_id, Role.event, event_text, **meta)
        task = prompt
        if files:
            task = ((prompt.strip() or "(The user sent these files without a message.)")
                    + "\n\n" + att.manifest(files, sees_images=owner.sees_images))
            meta = {**meta, "attachments": [a.id for a in files]}
        meta = {**meta, "root": meta.get("message_id") or meta.get("root") or _new_id()}
        if running is not None and await self._steer(running, task, meta, now=now):
            return [running]
        if broadcast:
            jobs = []
            for aid in targets:
                agent = load_agent(aid)
                t = task if aid == owner.id or not files else (
                    (prompt.strip() or "(The user sent these files without a message.)")
                    + "\n\n" + att.manifest(files, sees_images=agent.sees_images))
                jobs.append(await self._submit(Job(
                    kind=JobKind.turn, origin_thread_id=thread_id, assignee_agent_id=aid,
                    task=t, depth=0, chain=[aid], pool=agent.pool,
                    meta={**meta, "everyone": True})))
            return jobs
        if len(targets) > 1:
            meta = {**meta, "then": targets[1:], "prompt": prompt}
        job = Job(kind=JobKind.turn, origin_thread_id=thread_id, assignee_agent_id=owner.id,
                  task=task, depth=0, chain=[owner.id], pool=owner.pool,
                  meta={**meta, **({"event": event_text} if event_text else {})})
        return [await self._submit(job)]

    # ------------------------------------------------------------ messages mid-request

    async def _steer(self, running: Job, text: str, meta: dict[str, Any], *, now: bool = False) -> bool:
        """Leave a message for a turn that's running. False: it ended just now, so the
        message needs a turn of its own."""
        row = steering.add(running, message_id=meta["message_id"], text=text, meta=meta, now=now)
        if now:
            await self.broker.request_interrupt(running.id)
        job = load_job(running.id)
        if job is not None and job.status == JobStatus.running:
            return True  # it takes the message, or hands it on when it ends (_release_messages)
        if not steering.move(row.id, steering.QUEUED):
            return True  # its worker saw the message first and dealt with it
        await self.update_message(row.message_id, steer=None)
        return False

    async def hurry_message(self, message_id: str) -> bool:
        """Send now for a message that was left for the next action. False: it isn't waiting."""
        row = steering.hurry(message_id)
        if row is None:
            return False
        # Shown before the worker is told, so it can't have marked it picked up already.
        if steering.waiting(row.job_id, now=True):
            await self.update_message(message_id, steer={
                "status": steering.WAITING, "job_id": row.job_id, "agent": _agent_name(row.agent_id),
                "now": True})
        await self.broker.request_interrupt(row.job_id)
        return True

    async def _take_messages(self, agent: AgentDef, deps: RunDeps, *, step: int | None = None,
                             where: str = "") -> list[dict]:
        """The messages you sent since the last look, now the running turn's to act on.
        `where`: "interrupted" when one cut off what it was doing (`step`: which next action).
        Never raises: a message it can't read now waits for the next look."""
        if deps.replay is not None or not deps.job_id:
            return []
        try:
            if not steering.waiting(deps.job_id) or await self._stop_pending(deps.job_id):
                return []  # after Stop the run is about to end: don't show them as picked up
            rows = steering.settle(deps.job_id, steering.PICKED_UP, step=step)
        except Exception as e:
            log.warning("job %s: couldn't look for new messages: %s", deps.job_id, e)
            return []
        for row in rows:
            entry = steering.entry(row)
            deps.attachment_ids.extend(a for a in entry["attachments"] if a not in deps.attachment_ids)
            try:
                def since(t: datetime) -> float:
                    return (_now() - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds()

                message_span(agent.name, row.text, step, since(row.created_at),
                             interrupted=where == "interrupted",
                             now_waited_s=since(row.now_at) if row.now_at else None)
                await self.update_message(row.message_id, steer={
                    "status": steering.PICKED_UP, "job_id": deps.job_id, "agent": agent.name,
                    "step": step, "where": where, "at": _now().isoformat(),
                    **({"passed_from": row.meta["passed_from"]} if (row.meta or {}).get("passed_from") else {})})
                await self.broker.publish(deps.thread_id, "message_picked_up", agent=agent.name,
                                          agent_id=agent.id, job_id=deps.job_id, step=step,
                                          where=where, depth=deps.depth)
            except Exception as e:  # the agent has it; only the display misses out
                log.warning("job %s: couldn't show message %s as picked up: %s", deps.job_id, row.id, e)
        return [steering.entry(row) for row in rows]

    async def release_left_messages(self) -> None:
        """Messages whose turn ended without passing them on (app/reconcile.py calls this)."""
        for job_id in steering.left_behind():
            log.warning("job %s ended with a message it never picked up; giving it a turn", job_id)
            await self._release_messages(job_id)

    async def _release_messages(self, job_id: str) -> None:
        """A job ended with messages it never picked up: each becomes a turn of its own, or,
        from a task, goes to the agent leading the conversation."""
        job = load_job(job_id)
        if job is None or job.status not in (JobStatus.done, JobStatus.failed):
            return
        if job.kind != JobKind.turn:
            if job.error == self.STOPPED:
                await self._drop_messages(job)
                return
            for row in steering.settle(job.id, steering.QUEUED):
                await self._pass_on(job, row)
            return
        for row in steering.settle(job.id, steering.QUEUED):
            await self.update_message(row.message_id, steer=self._passed(row))
            await self._submit(Job(
                kind=JobKind.turn, origin_thread_id=row.thread_id, assignee_agent_id=row.agent_id,
                task=row.text, depth=0, chain=[row.agent_id], pool=load_agent(row.agent_id).pool,
                meta=dict(row.meta or {})))

    async def _drop_messages(self, job: Job) -> None:
        """Messages sent before you pressed Stop: not picked up, and said so."""
        for row in steering.settle(job.id, steering.STOPPED):
            await self.update_message(row.message_id, steer={
                "status": steering.STOPPED, "job_id": job.id, "agent": _agent_name(job.assignee_agent_id)})

    @staticmethod
    def _passed(row) -> dict | None:
        """How a message shows once it's an ordinary turn: like any other, unless it was meant
        for a delegate, when it says who got it instead."""
        was_for = (row.meta or {}).get("passed_from")
        return {"status": "passed_on", "agent": _agent_name(row.agent_id), "passed_from": was_for} \
            if was_for else None

    # ------------------------------------------------------------ messages to a delegate

    async def steer_job(self, job_id: str, text: str, *, now: bool = False, **meta: Any) -> Message:
        """Write to an agent working on a delegated task (a sub-agent's and a goal team's
        included). It's picked up like a message to the agent you're talking to: at its next
        action, or right away with `now`. Raises SteerError when the task is over.

        Shown in the conversation as an event, not as something you said in it: an agent
        waiting for your answer there (ask_huddle, a goal's question) mustn't take it for one."""
        job = load_job(job_id)
        if job is None or job.kind != JobKind.task:
            raise SteerError("no such task")
        who = load_agent(job.assignee_agent_id)
        if job.status not in (JobStatus.queued, JobStatus.running) or await self._stop_pending(job.id):
            raise SteerError(f"{who.name} has already finished this task")
        text = text.strip()
        asker = _agent_name(job.requester_agent_id) if job.requester_agent_id else "whoever gave you this task"
        msg = await self.save_message(
            job.origin_thread_id, Role.event, text, agent_id=who.id, kind="to_delegate", to=who.name,
            job_id=job.id, depth=job.depth,
            steer={"status": steering.WAITING, "job_id": job.id, "agent": who.name, "now": now})
        steering.add(job, message_id=msg.id, now=now, meta={**meta, "message_id": msg.id, "said": text},
                     text=f"{text}\n(The user wrote this to you directly, about the task {asker} gave you. "
                          f"Say in your result what you did about it, so {asker} knows.)")
        if now:
            await self.broker.request_interrupt(job.id)
        await self._release_messages(job.id)  # if it ended just now
        return msg

    @staticmethod
    def _asked_of(job: Job) -> str:
        """What a task is, in short: a goal team member's is its action, not its whole briefing."""
        with db.session() as s:
            a = s.get(workitems.WorkItem, (job.meta or {}).get("goal_action") or "")
        return (a.title + (f"\n{a.objective}" if a.objective else "")) if a else job.task

    async def _pass_on(self, job: Job, row) -> None:
        """A delegate finished before it read your message: the agent leading the
        conversation gets it, in the turn it's on or in one of its own."""
        who, lead = _agent_name(job.assignee_agent_id), load_agent((job.chain or [job.requester_agent_id])[0])
        said = str((row.meta or {}).get("said") or row.text)
        text = (f"[The user wrote this to {who} about a task {who} was working on, but {who} had finished "
                f"before reading it. The task: {_brief(self._asked_of(job), 600)}\n"
                f"It's for you now: answer it, or give {who} what's still to do.]\n{said}")
        meta = {**{k: v for k, v in (row.meta or {}).items() if k != "said"}, "passed_from": who}
        meta["root"] = meta["message_id"]
        running = steering.running_turn(job.origin_thread_id, lead.id)
        if running is not None and not await self._stop_pending(running.id):
            await self.update_message(row.message_id, steer={
                "status": steering.WAITING, "job_id": running.id, "agent": lead.name, "passed_from": who,
                "now": False})
            steering.add(running, message_id=row.message_id, text=text, meta=meta)
            await self._release_messages(running.id)  # if it ended just now
            return
        await self.update_message(row.message_id, steer={
            "status": "passed_on", "agent": lead.name, "passed_from": who})
        await self._submit(Job(kind=JobKind.turn, origin_thread_id=job.origin_thread_id,
                               assignee_agent_id=lead.id, task=text, depth=0, chain=[lead.id],
                               pool=lead.pool, meta=meta))

    async def member_joined(self, thread: Thread, agent_id: str) -> None:
        """Note in the transcript that an agent joined, and tell the sidebar."""
        name = _agent_name(agent_id) or "An agent"
        await self.save_message(thread.id, Role.event, f"{name} joined the huddle.",
                                kind="huddle_join", agent_id=agent_id)
        await self.broker.publish(thread.id, "huddle", members=huddles.members(thread),
                                  lead=huddles.lead(thread))

    async def _next_in_huddle(self, job: Job, reply: str | None) -> None:
        """After a turn in a huddle: queue the next agent, if any. First the rest of the
        agents you mentioned (meta["then"]), then members agents @mentioned in their replies
        (meta["asked"]), within the conversations setting huddle_agent_turns: how many turns
        agents may set off after one message of yours."""
        meta = job.meta or {}
        with db.session() as s:
            thread = s.get(Thread, job.origin_thread_id)
        if thread is None or thread.deleted_at is not None or not thread.huddle:
            return
        then = [a for a in meta.get("then") or [] if huddles.is_member(thread, a)]
        asked = [x for x in meta.get("asked") or [] if huddles.is_member(thread, x[0])]
        root = meta.get("root") or meta.get("message_id") or job.id
        if reply:
            # A goal's huddle: agents talk to each other for the goal's whole life, so the
            # cap is what's left of the goal's turn limit (each such turn counts toward it),
            # not the per-message huddle_agent_turns meant for chats with you.
            goal_left = workitems.huddle_turns_left(thread.id)
            limit = goal_left if goal_left is not None else int(
                context.get_settings().get("huddle_agent_turns", 3))
            here = [a for a in huddles.candidates() if huddles.is_member(thread, a.id)]
            pending = set(then) | {x[0] for x in asked}
            # @mentions, and members it spoke to by name at the end ("Duke, your view?")
            said = huddles.mentions(reply, here)
            said += [a for a in huddles.addressed(reply, here) if a not in said]
            new = [a for a in said if a != job.assignee_agent_id and a not in pending]
            if meta.get("asked_by"):
                # Answering a team member's ask_huddle question: its task is waiting for
                # this reply and picks it up; mentioning it isn't a turn of its own.
                new = [a for a in new if _agent_name(a) != meta["asked_by"]]
            # The cap is shared by every turn that follows one message of yours, including
            # agents answering an @huddle at the same time (reserved atomically in Valkey).
            if goal_left is not None:
                room = min(len(new), goal_left)
                workitems.count_huddle_turns(thread.id, room)
            else:
                room = await self.broker.reserve_turns(root, len(new), limit)
            me = _agent_name(job.assignee_agent_id)
            asked += [[a, me] for a in new[:room]]
            if new[room:] and goal_left is not None:
                await self.save_message(
                    thread.id, Role.event,
                    f"{me} mentioned " + ", ".join(_agent_name(a) or "?" for a in new[room:])
                    + " but the goal has used its turn limit, so they weren't asked. Raise the "
                    "goal's turn limit to let the team carry on.", kind="huddle_limit")
            elif new[room:]:
                await self.save_message(
                    thread.id, Role.event,
                    f"{me} mentioned " + ", ".join(_agent_name(a) or "?" for a in new[room:])
                    + f", but agents can take only {limit} turn(s) after a message of yours; "
                    "mention them yourself to continue.", kind="huddle_limit")
        keep = {k: v for k, v in meta.items()
                if k in ("message_id", "attachments", "channel_id", "chat_id",
                         "channel_message_id", "via", "prompt", "cautious", "root", "reply_to", "voice")}
        if then:
            nxt = load_agent(then[0])
            task = meta.get("prompt") or job.task
            files = att.in_thread(thread.id, list(meta.get("attachments") or []))
            if files:
                task = ((task.strip() or "(The user sent these files without a message.)")
                        + "\n\n" + att.manifest(files, sees_images=nxt.sees_images))
            new_meta = {**keep, "then": then[1:], "asked": asked}
        elif asked:
            (aid, by), asked = asked[0], asked[1:]
            nxt = load_agent(aid)
            task = (f"[{by} mentioned you in the huddle.] Read what {by} said in the catch-up "
                    "above and answer it.")
            keep.pop("attachments", None)
            keep.pop("reply_to", None)
            new_meta = {**keep, "asked": asked, "mentioned_by": by}
        else:
            return
        nj = Job(kind=JobKind.turn, origin_thread_id=thread.id, assignee_agent_id=nxt.id,
                 task=task, depth=0, chain=[nxt.id], pool=nxt.pool, meta=new_meta)
        await self._submit(nj)

    async def _submit(self, job: Job) -> Job:
        job.trace_parent = job.trace_parent or current_traceparent()
        if not (job.meta or {}).get("goal_id"):
            # Work in a goal's conversation, or delegated from it, belongs to the goal:
            # traced as the goal's (telemetry.job_span) and never planned as next actions.
            g = workitems.goal_for_thread(job.origin_thread_id)
            if g is not None:
                job.meta = {**(job.meta or {}), "goal_id": g.id}
        with db.session() as s:
            s.add(job)
            s.commit()
            s.refresh(job)
        await self.broker.enqueue(job.pool, job.id)
        await self.broker.publish(job.origin_thread_id, "job_queued", job_id=job.id,
                                  kind=job.kind, pool=job.pool, agent_id=job.assignee_agent_id)
        return job

    # ------------------------------------------------------------ execution (workers)

    async def execute(self, job_id: str, worker: str) -> None:
        """Run a job delivered to a worker. Safe to call again for a redelivered job.

        Returns normally when you stop the job (Stop in the UI), so the worker acks it;
        raises CancelledError only when the worker itself is shutting down or dying.
        """
        job = load_job(job_id)
        if job is None or job.status in (JobStatus.done, JobStatus.failed):
            # Unknown, or already finished before a crash prevented the ack (and maybe
            # before it passed on the messages it hadn't picked up).
            await self._release_messages(job_id)
            return
        if await self.broker.stop_requested(job.id):
            await self._stopped(job)  # stopped while it waited in the queue
            return
        attempts = job.attempts + 1
        if attempts > settings.max_attempts:
            await self._give_up(job)
            await self._release_messages(job.id)
            return
        job = update_job(job.id, status=JobStatus.running, attempts=attempts, worker=worker,
                         started_at=_now())
        if attempts > 1:
            await self.broker.publish(job.origin_thread_id, "job_retry", job_id=job.id,
                                      attempt=attempts, worker=worker)
        stopped = asyncio.Event()
        work = asyncio.create_task(self._execute(job, worker))
        watch = asyncio.create_task(self._watch_stop(job.id, work, stopped))
        try:
            await work
        except asyncio.CancelledError:
            me = asyncio.current_task()
            shutting_down = bool(me and getattr(me, "cancelling", lambda: 0)())  # 3.11+
            if stopped.is_set() and not shutting_down:
                await self._stopped(load_job(job.id))  # you pressed Stop: a finished job
                return
            raise  # shutdown or crash: leave it for another worker
        finally:
            watch.cancel()
        await self._release_messages(job.id)

    async def _execute(self, job: Job, worker: str) -> None:
        assignee = load_agent(job.assignee_agent_id)
        # Changes made while this job runs are the agent's (app/audit.py, the sentry's R5).
        audit.set_agent(assignee.id, assignee.name, job.id)
        with job_span(job, assignee.name, worker) as span:
            # Shown as running on the Activity page while it lasts (app/activity.py).
            async with activity.job_running(self.broker.r, job, assignee, worker):
                if job.kind == JobKind.turn:
                    await self._run_turn(job)
                else:
                    await self._run_task(job)
            set_output(span, (load_job(job.id).result or {}).get("reply")
                       or load_job(job.id).result)

    async def _watch_stop(self, job_id: str, work: asyncio.Task, stopped: asyncio.Event) -> None:
        """Cancel `work` once you press Stop. Polls, so a missed message can't lose a stop."""
        while not work.done():
            await asyncio.sleep(settings.stop_poll)
            try:
                if await self.broker.stop_requested(job_id):
                    stopped.set()
                    work.cancel()
                    return
            except Exception as e:  # Valkey hiccup: keep running, check again
                log.warning("stop check for job %s failed: %s", job_id, e)

    # ------------------------------------------------------------ stopping

    STOPPED = "Stopped by you."

    async def stop_thread(self, thread_id: str) -> dict:
        """Stop everything still queued or running in a conversation: the turn and every
        task delegated from it, on whichever workers they are. Running jobs stop within
        about AHQ_STOP_POLL seconds; queued ones never start."""
        if thread_id in self._handing_out:  # a message being routed has no job to stop yet
            self._stopped_at[thread_id] = time.monotonic()
        return await self._stop_work(thread_id)

    async def _stop_work(self, thread_id: str) -> dict:
        with db.session() as s:
            jobs = s.exec(select(Job).where(
                Job.origin_thread_id == thread_id,
                Job.status.in_([JobStatus.queued, JobStatus.running]))).all()
        # Flags first: a worker that picks up a queued job after this sees the flag.
        for j in jobs:
            await self.broker.request_stop(j.id)
        for j in jobs:
            if j.status == JobStatus.queued:
                await self._stopped(load_job(j.id))
        if jobs:
            await self.save_message(thread_id, Role.event, self.STOPPED, kind="stopped",
                                    job_ids=[j.id for j in jobs])
        workitems.stopped(thread_id)  # a goal's conversation: don't let the runner restart it
        await self.broker.publish(thread_id, "status", state="idle")
        return {"stopped": len(jobs), "job_ids": [j.id for j in jobs]}

    async def _stop_pending(self, job_id: str) -> bool:
        try:
            return bool(await self.broker.stop_requested(job_id))
        except Exception as e:  # Valkey hiccup: the watcher will still catch a stop
            log.warning("stop check for job %s failed: %s", job_id, e)
            return False

    async def _stopped(self, job: Job | None) -> None:
        """Record a job you stopped. Safe to call twice; the second call does nothing.

        Shielded: a delegated task can run inside its delegator's own asyncio task (a
        single-slot worker), so the stop that cancels the delegator can land while this is
        half done: the job marked failed, but its card left on "working" and the waiting
        delegator never told. The bookkeeping finishes either way."""
        await asyncio.shield(self._record_stopped(job))

    async def _record_stopped(self, job: Job | None) -> None:
        if job is None or job.status in (JobStatus.done, JobStatus.failed):
            return
        result = WorkResult(status="failed", summary=self.STOPPED)
        update_job(job.id, status=JobStatus.failed, error=self.STOPPED,
                   result=result.model_dump(), finished_at=_now())
        await self._pad_done(job.id)
        skills.finish_job(job.id, "stopped")
        learning.job_finished(job.id, "stopped")  # not a failure worth reflecting on
        await self._drop_messages(job)
        await self.broker.publish(job.origin_thread_id, "job_stopped", job_id=job.id,
                                  kind=job.kind, agent_id=job.assignee_agent_id)
        if job.kind != JobKind.task:
            return
        assignee = load_agent(job.assignee_agent_id)
        requester = load_agent(job.requester_agent_id) if job.requester_agent_id else None
        await self.broker.publish(job.origin_thread_id, "delegation_finished", job_id=job.id,
                                  from_agent=requester.name if requester else None,
                                  to_agent=assignee.name,
                                  result={**result.model_dump(), "status": "stopped"},
                                  depth=job.depth)
        if (job.meta or {}).get("message_id"):
            await self.update_message(
                job.meta["message_id"],
                content=f"{assignee.name} → {requester.name if requester else 'you'}: [stopped] {self.STOPPED}",
                status="stopped", result={**result.model_dump(), "status": "stopped"},
                finished_at=_now().isoformat())
        if assignee.is_subagent:
            subagents.retire(assignee.id)
        if (job.meta or {}).get("goal_action"):
            workitems.team_stopped(job)  # its action goes back to do
        # Wake a delegator still waiting on it (normally stopped too). No report turn:
        # you stopped the work, so nobody should start talking about it.
        await self.broker.push_result(job.id, result.model_dump())

    async def _give_up(self, job: Job) -> None:
        msg = f"Abandoned after {settings.max_attempts} attempts (workers kept dying)."
        result = WorkResult(status="failed", summary=msg)
        update_job(job.id, status=JobStatus.failed, error=msg, result=result.model_dump(),
                   finished_at=_now())
        if job.kind == JobKind.turn:
            await self.save_message(job.origin_thread_id, Role.event, f"Error: {msg}", kind="error")
        else:
            await self._finish_task(job, result)

    # ------------------------------------------------------------ turns

    async def _node_run_agent(self, state: TurnState, config) -> TurnState:
        # The checkpoint key is the conversation's ID, or "<ID>:<agent>" for a huddle
        # member other than the one it started with (huddles.checkpoint_key).
        thread_id = state.get("thread_id") or config["configurable"]["thread_id"]
        agent = load_agent(state["agent_id"])
        history = ModelMessagesTypeAdapter.validate_python(state.get("history") or [])
        job = load_job(state["job_id"]) if state.get("job_id") else None
        if job and (job.meta or {}).get("voice"):
            agent = spoken.for_talking(agent)
        deps = RunDeps(thread_id=thread_id, agent_id=agent.id, depth=0, chain=[agent.id],
                       job_id=state.get("job_id"), attachment_ids=list(state.get("attachments") or []),
                       cautious=bool(job and (job.meta or {}).get("cautious")),
                       voice=bool(job and (job.meta or {}).get("voice")),
                       watcher=interrupt.Watcher(self.broker, job.id) if job else None)
        prompt = state["prompt"]
        with db.session() as s:
            thread = s.get(Thread, thread_id)
        if thread is not None and thread.huddle:
            # What the others said since this agent last spoke: read now, when the turn
            # runs, so it includes the replies of the agents that answered before it.
            try:
                window, _ = await context.window_for(agent)
            except Exception:
                window = 8192
            heard = huddles.catch_up(thread, agent.id,
                                     exclude_message_id=(job.meta or {}).get("message_id") if job else None,
                                     budget_chars=max(2000, int(window * 3.5 * 0.3)))
            heard = huddles.with_reply_note(
                heard, huddles.reply_note((job.meta or {}).get("reply_to") if job else None, agent.id))
            if job and (job.meta or {}).get("everyone"):
                prompt = ("[The user addressed everyone in the huddle with this message. The other "
                          "members are answering at the same time, so give your own answer.]\n"
                          + prompt)
            if heard:
                prompt = heard + "\n\n" + prompt
        async with self._interruptible(deps):
            try:
                reply, messages = await self.run_with_plan(agent, prompt, deps, history=history, job=job)
            finally:
                save_trace(deps.job_id, deps.trace)
                opened.keep(deps.job_id, deps.opened, deps.collected)
        return {"reply": reply,
                "history": ModelMessagesTypeAdapter.dump_python(messages, mode="json")}

    @contextlib.asynccontextmanager
    async def _interruptible(self, deps: RunDeps):
        """While a job's agent works: Send now can interrupt it, and work it was waiting for
        when that happened reports back once it's done (unless it was stopped)."""
        watching = asyncio.create_task(deps.watcher.watch()) if deps.watcher else None
        try:
            yield
        finally:
            if watching is not None:
                watching.cancel()
            me = asyncio.current_task()
            if deps.left_working and not (me and me.cancelling()):
                await self._report_left(deps.left_working)

    async def _run_turn(self, job: Job) -> None:
        if self.graph is None:
            raise RuntimeError("this process has no checkpointer; it cannot run turns")
        thread_id = job.origin_thread_id
        with db.session() as s:
            thread = s.get(Thread, thread_id)
        key = huddles.checkpoint_key(thread, job.assignee_agent_id) if thread else thread_id
        # One turn at a time per checkpoint: per conversation, or per member in a huddle, so
        # huddle members can answer at the same time (each has its own history).
        lock = self.broker.thread_lock(key, ttl=self.LOCK_TTL)
        async with released_slot():  # don't hold a slot while queued behind another turn
            await lock.acquire()
        lost = asyncio.Event()
        keeper = asyncio.create_task(self._keep_lock(lock, lost, key))
        taken_over = False
        updates: asyncio.Task | None = None  # voice mode: a word now and then while it works
        try:
            await self.broker.publish(thread_id, "status", state="thinking",
                                      agent_id=job.assignee_agent_id, job_id=job.id)
            if (job.meta or {}).get("voice"):
                await voice_times.note(self.broker.r, job.id, trace=current_traceparent() or "")
                updates = asyncio.create_task(spoken_updates.keep_posted(
                    self.broker, job, load_agent(job.assignee_agent_id),
                    lambda: getattr(self._speakers.get(job.id), "until", 0.0)))
            # A chat still called "Chat with …" is named now, while the agent works, from what
            # you asked (a greeting leaves it for the next turn), not after the reply.
            titles.title_soon(thread_id, self.broker, early=True)
            out = await self._unless_lost(self.graph.ainvoke(
                # attachments always set: graph state carries over between turns otherwise
                {"agent_id": job.assignee_agent_id, "prompt": job.task, "job_id": job.id,
                 "attachments": list((job.meta or {}).get("attachments") or []),
                 "thread_id": thread_id},
                config={"configurable": {"thread_id": key}}), lost)
            reply = out["reply"]
            if updates is not None:
                updates.cancel()  # the reply comes now
            if lost.is_set():  # lost just as the graph finished: don't save over another turn
                raise LockLost()
            if await self._stop_pending(job.id):
                # You pressed Stop while the reply was being written: a delegate stopped a
                # moment earlier can hand the lead its "stopped" result, and the lead answers
                # before its own stop lands. No reply after Stop.
                await self._stopped(load_job(job.id))
                return
            pages = opened.for_answer(job.id, reply)
            speaker = self._speakers.get(job.id)
            msg = await self.save_message(thread_id, Role.agent, reply, agent_id=job.assignee_agent_id,
                                          job_id=job.id, **({"pages": pages} if pages else {}),
                                          **({"voice": True} if speaker else {}))
            if speaker:
                await speaker.finish(reply)
            await att.link_outputs(self, job.id, msg.id)  # files the agent made this turn
            await notifications.reply_back(self, thread_id, job, reply, _agent_name(job.assignee_agent_id),
                                           message_id=msg.id)
            if (job.meta or {}).get("kind") in ("mqtt", "webhook"):
                # Before the job is done, so whatever waits on the job sees the event in memory
                await self._capture_event(job, reply)
            update_job(job.id, status=JobStatus.done, result={"reply": reply}, finished_at=_now())
            skills.finish_job(job.id, "done")
            learning.job_finished(job.id, "done")
            await self._pad_done(job.id)
            await self._huddle_continue(job, reply)
        except LockLost:
            current = load_job(job.id)
            if current and (current.attempts != job.attempts or current.worker != job.worker):
                # Another worker reclaimed this same job (this one stalled past its heartbeat)
                # and runs it now: leave the job and the conversation to that run.
                taken_over = True
                log.warning("turn %s lost its conversation lock; worker %s runs it again now",
                            job.id, current.worker)
                return
            log.warning("turn %s lost its conversation lock; stopping it", job.id)
            await self._turn_failed(job, thread_id, LOST_LOCK_MESSAGE)
        except Exception as e:
            log.exception("turn %s failed", job.id)
            await self._turn_failed(job, thread_id, str(e))
        finally:
            keeper.cancel()
            if updates is not None:
                updates.cancel()
            self._speakers.pop(job.id, None)
            with contextlib.suppress(LockError):  # a lost lock isn't ours to release any more
                await lock.release()
            if not taken_over:
                with contextlib.suppress(Exception):  # the page drops it with the status too
                    await self.broker.draft(thread_id, agent_id=job.assignee_agent_id, job_id=job.id,
                                            at=0, text="", state="over")
                await self.broker.publish(thread_id, "status", state="idle",
                                          agent_id=job.assignee_agent_id)

    async def _turn_failed(self, job: Job, thread_id: str, error: str) -> None:
        """Record a failed turn: the error in the chat (and on its channel), the job failed."""
        await self.save_message(thread_id, Role.event, f"Error: {error}", kind="error")
        if (job.meta or {}).get("channel_id"):
            await notifications.reply_back(self, thread_id, job, f"That turn failed: {error}",
                                           _agent_name(job.assignee_agent_id))
        update_job(job.id, status=JobStatus.failed, error=error, finished_at=_now())
        skills.finish_job(job.id, "failed")
        learning.job_finished(job.id, "failed")
        await self._pad_done(job.id)
        await self._huddle_continue(job, None)  # the other agents you asked still answer

    async def _huddle_continue(self, job: Job, reply: str | None) -> None:
        try:
            await self._next_in_huddle(job, reply)
        except Exception:  # the reply is saved; a missing next turn mustn't fail this one
            log.exception("huddle: couldn't queue the next turn after %s", job.id)

    # The conversation lock lives LOCK_TTL seconds and is renewed every LOCK_RENEW, so a
    # renewal can fail twice (a Valkey blip) before the lock lapses.
    LOCK_TTL = 60
    LOCK_RENEW = 20

    @classmethod
    async def _keep_lock(cls, lock, lost: asyncio.Event, key: str) -> None:
        while True:
            await asyncio.sleep(cls.LOCK_RENEW)
            try:
                await lock.extend(cls.LOCK_TTL, replace_ttl=True)
            except LockNotOwnedError:  # it expired (a long stall, Valkey down): maybe taken
                log.warning("conversation lock %s expired before it was renewed", key)
                lost.set()
                return
            except (LockError, RedisError, OSError) as e:
                log.warning("couldn't renew conversation lock %s (%s); trying again", key, e)

    @staticmethod
    async def _unless_lost(work, lost: asyncio.Event):
        """Await `work`, but cancel it and raise LockLost if the lock is lost first, so a
        turn that no longer holds the conversation stops writing its history."""
        work = asyncio.ensure_future(work)
        watch = asyncio.ensure_future(lost.wait())
        try:
            await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
        except BaseException:  # this turn was cancelled (Stop, shutdown): so is the work
            work.cancel()
            # Let the work finish its own cleanup before this returns: it records where it
            # got to (a plan saved as interrupted, so the next worker resumes it). Seen
            # 2026-12-09: without the wait, a worker going away mid-step could finish first,
            # and the plan was left "working" (the deploy's SQLite test run).
            with contextlib.suppress(BaseException):
                await asyncio.wait({work}, timeout=CLEANUP_WAIT_S)
            raise
        finally:
            watch.cancel()
        if work.done():
            return work.result()
        work.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await work
        raise LockLost()

    # ------------------------------------------------------------ tasks

    async def _run_task(self, job: Job) -> None:
        assignee = load_agent(job.assignee_agent_id)
        requester = load_agent(job.requester_agent_id) if job.requester_agent_id else None
        deps = RunDeps(thread_id=job.origin_thread_id, agent_id=assignee.id, depth=job.depth,
                       chain=list(job.chain), job_id=job.id,
                       attachment_ids=list((job.meta or {}).get("attachments") or []),
                       cautious=bool((job.meta or {}).get("cautious")),
                       watcher=interrupt.Watcher(self.broker, job.id))
        await self.broker.publish(job.origin_thread_id, "delegation_started", job_id=job.id,
                                  from_agent=requester.name if requester else None,
                                  to_agent=assignee.name, task=job.task,
                                  background=job.background, depth=job.depth,
                                  worker=job.worker, parent_job_id=job.parent_job_id)
        if (job.meta or {}).get("message_id"):
            await self.update_message(job.meta["message_id"], status="working", worker=job.worker)
        if assignee.is_subagent and assignee.retired:
            result = WorkResult(status="failed", summary=f"{assignee.name} expired before a "
                                "worker could start it (the workers were busy). Try again later.")
            update_job(job.id, status=JobStatus.failed, error=result.summary,
                       result=result.model_dump(), finished_at=_now())
            await self._finish_task(job, result)
            return
        try:
            if job.attempts <= 1:  # sent alongside: a slow chat app mustn't hold up the work
                notice = asyncio.create_task(self._notice_delegation(job, requester, assignee))
                self._notices.add(notice)
                notice.add_done_callback(self._notices.discard)
            async with self._interruptible(deps):
                try:
                    prompt = job.task + await self._earlier_pads(job, assignee)
                    result, _ = await self.run_with_plan(assignee, prompt, deps, as_worker=True, job=job)
                finally:
                    save_trace(job.id, deps.trace)
                    opened.keep(job.id, deps.opened, deps.collected)
            result = as_work_result(result)
            result.sources += [Source(**x) for x in opened.unlisted(
                deps.opened, [x.model_dump() for x in result.sources])]
            made = att.made_by_job(job.id)
            if made:  # so the delegator knows the files exist and can use them
                listing = "\n".join(f"- {att.ref(a.id)}: {a.name} ({att.human_size(a.size)})" for a in made)
                result.details = (result.details + "\n\n" if result.details else "") + \
                    f"Files {assignee.name} attached (in this conversation):\n{listing}"
            update_job(job.id, status=JobStatus.done, result=result.model_dump(),
                       finished_at=_now())
        except Exception as e:
            log.exception("task %s failed", job.id)
            result = WorkResult(status="failed", summary=f"{assignee.name} hit an error: {e}")
            update_job(job.id, status=JobStatus.failed, error=str(e),
                       result=result.model_dump(), finished_at=_now())
        await self._finish_task(job, result)

    async def _finish_task(self, job: Job, result: WorkResult) -> None:
        team = bool((job.meta or {}).get("goal_action"))
        if team:
            # A goal team member: its result goes on its action (app/workitems.py) first,
            # since the job already shows as finished and the goal runner must not see a
            # finished team job whose action is still being worked.
            workitems.team_result(job, result.status, result.summary,
                                  "\n\n".join(x for x in (steering.told(job.id, _agent_name(job.assignee_agent_id)),
                                                            result.details.strip(),
                                                            sources_text(result)) if x))
        skills.finish_job(job.id, result.status)
        learning.job_finished(job.id, result.status)
        await self._pad_done(job.id)  # after team_result: nothing may await before it
        assignee = load_agent(job.assignee_agent_id)
        requester = load_agent(job.requester_agent_id) if job.requester_agent_id else None
        await self.broker.publish(job.origin_thread_id, "delegation_finished", job_id=job.id,
                                  from_agent=requester.name if requester else None,
                                  to_agent=assignee.name, result=result.model_dump(),
                                  depth=job.depth)
        text = (f"{assignee.name} → {requester.name if requester else 'you'}: "
                f"[{result.status}] {result.summary}")
        message_id = (job.meta or {}).get("message_id")
        updated = message_id and await self.update_message(
            message_id, content=text, status=result.status, result=result.model_dump(),
            finished_at=_now().isoformat())
        if updated:
            await att.link_outputs(self, job.id, message_id)  # files the assignee made
        goal_huddle = bool((job.meta or {}).get("goal_huddle"))
        if not updated and not goal_huddle:  # a job queued before this version: no message yet
            await self.save_message(
                job.origin_thread_id, Role.event, text,
                agent_id=assignee.id, kind="delegation_result", job_id=job.id,
                result=result.model_dump(), status=result.status,
                # Both sides of the exchange, so the UI can show it as a thread between the two.
                task=job.task, requester_id=requester.id if requester else None,
                requester=requester.name if requester else None, assignee=assignee.name,
                background=job.background, depth=job.depth,
                started_at=job.created_at.isoformat() if job.created_at else None)
        if (job.meta or {}).get("huddle") and (goal_huddle or not team):
            await self._post_finding(job, assignee, result)
        await self._capture_delegation(job, assignee, result)
        if assignee.is_subagent:
            subagents.retire(assignee.id)  # one task each; frees the slot for the next
        # Wake a waiting delegator, if there is one.
        await self.broker.push_result(job.id, result.model_dump())
        # Background jobs (including waits that timed out) report into the origin thread.
        # Goal team results don't: the board is where the goal's agent reads them.
        if load_job(job.id).background and not team:
            await self._report_background(job, assignee, result)

    async def _notice_delegation(self, job: Job, requester: AgentDef | None, assignee: AgentDef) -> None:
        """A notice you can reply to, for channels that asked for these (off by default)."""
        await subagents.notify({
            "type": "delegation", "agent": assignee.name, "from": requester.name if requester else "",
            "task": self._asked_of(job), "job_id": job.id,
            "thread_id": job.origin_thread_id,
            "link": notifications.link(f"/chat/{job.origin_thread_id}")})

    async def _report_background(self, job: Job, assignee: AgentDef, result: WorkResult) -> None:
        """Wake the agent you're talking to with a background task's result, unless it has it
        already (it waited for the job after all: wait_for_job)."""
        if not await self.broker.claim_report(job.id):
            return
        pointer = await self._pad_pointer(job.id, assignee.name)
        await self.enqueue_turn(job.origin_thread_id,
                                self._report_prompt(job, assignee, result)
                                + (f"\n{pointer}" if pointer else ""),
                                from_user=False, report_for=job.id,
                                agent_id=(job.chain or [None])[0],
                                **({"cautious": True} if (job.meta or {}).get("cautious") else {}))

    async def _report_left(self, job_ids: set[str]) -> None:
        """A turn you interrupted while it waited on other agents is over, and it didn't
        collect these: they report back like background tasks. The flag goes on first, so a
        task finishing right now reports itself or is seen as finished here."""
        for job_id in list(job_ids):
            job = update_job(job_id, background=True)
            if job.status in (JobStatus.done, JobStatus.failed) and job.result and job.error != self.STOPPED:
                await self._report_background(job, load_agent(job.assignee_agent_id),
                                              as_work_result(WorkResult(**job.result)))

    async def stop_job(self, job_id: str) -> int:
        """Stop one delegated task and everything delegated from it. Returns how many jobs."""
        with db.session() as s:
            first = s.get(Job, job_id)
            live = s.exec(select(Job).where(Job.origin_thread_id == first.origin_thread_id,
                                            Job.status.in_([JobStatus.queued, JobStatus.running]))).all()
        family = {job_id}
        while more := {j.id for j in live if j.parent_job_id in family} - family:
            family |= more
        jobs = [j for j in live if j.id in family]
        for j in jobs:  # flags first, as in stop_thread
            await self.broker.request_stop(j.id)
        for j in jobs:
            if j.status == JobStatus.queued:
                await self._stopped(load_job(j.id))
        return len(jobs)

    async def _join_for_delegation(self, deps: RunDeps, me: AgentDef, target: AgentDef) -> bool:
        """Delegating from a huddle's chat (not from inside another task) to a full agent:
        it joins the huddle. Returns whether its findings should be posted there."""
        if deps.depth != 0 or target.is_subagent or me.is_subagent:
            return False
        with db.session() as s:
            thread = s.get(Thread, deps.thread_id)
        if thread is None or not thread.huddle or not huddles.is_member(thread, me.id):
            return False
        try:
            thread, joined = huddles.add_member(thread.id, target.id)
        except huddles.HuddleError:
            return False
        if joined:
            await self.member_joined(thread, target.id)
        return True

    async def _post_finding(self, job: Job, assignee: AgentDef, result: WorkResult) -> None:
        """A delegate in a huddle posts what it found as its own message."""
        if result.summary == self.STOPPED:
            return
        requester = load_agent(job.requester_agent_id) if job.requester_agent_id else None
        body = result.summary.strip()
        if result.details.strip():
            body += "\n\n" + result.details.strip()
        if result.sources:
            body += "\n\n" + sources_text(result)
        if result.status == "failed":
            body = "I couldn't finish this. " + body
        elif result.status == "partial":
            body = "I got partway. " + body
        if (job.meta or {}).get("goal_huddle") and requester is not None:
            body = f"@{requester.name} " + body  # a goal action's result, to its lead
        pages = opened.for_answer(job.id, body)
        await self.save_message(job.origin_thread_id, Role.agent, body, agent_id=assignee.id,
                                job_id=job.id, kind="huddle_finding", status=result.status,
                                **({"pages": pages} if pages else {}),
                                requester_id=requester.id if requester else None,
                                requester=requester.name if requester else None)

    @staticmethod
    def _report_prompt(job: Job, assignee: AgentDef, result: WorkResult) -> str:
        told = steering.told(job.id, assignee.name)
        told = f"{told}\n\n" if told else ""
        if (job.meta or {}).get("huddle"):
            return (f"[Background job {job.id} finished]\n"
                    f"{assignee.name} was asked: {job.task}\n"
                    f"Result: {result.model_dump_json()}\n\n"
                    + (f"({assignee.name}'s pronouns: {assignee.pronouns.strip()})\n"
                       if assignee.pronouns.strip() else "")
                    + told + huddles.posted_note(assignee.name)
                    + " Do not start new work unless the result requires it.")
        return (f"[Background job {job.id} finished]\n"
                f"{assignee.name} was asked: {job.task}\n"
                f"Result: {result.model_dump_json()}\n\n"
                + (f"({assignee.name}'s pronouns: {assignee.pronouns.strip()})\n"
                   if assignee.pronouns.strip() else "")
                + told + f"Report this outcome to the user now as {assignee.name}'s work: say you had "
                f"asked {assignee.name} and what they reported, in your own words. Do not start "
                "new work unless the result requires it.")

    # ------------------------------------------------------------ agents

    def build_agent(self, agent: AgentDef, *, as_worker: bool, on_fallback: bool = False,
                    window: int | None = None,
                    thread_id: str | None = None,
                    model_settings: ModelSettings | None = None,
                    request_budget: int | None = None, budget_note: str = BUDGET_NOTE,
                    step: bool = False, remind_after: int = 0,
                    fresh_after: int = 0, record: takestock.Record | None = None,
                    can_watch: bool = False, live: live_reply.LiveReply | None = None) -> Agent:
        """`step`: one next action of a planned request (app/nextactions.py): it hands in a
        WorkResult like a delegate, without the chat-only tools (goal board, huddle note).
        `can_watch`: one of its models takes video (video.watcher). `live`: sends what it
        writes to the chat as it comes (app/live_reply.py).

        The instructions hold only what is the same from one run to the next, so the model
        server can reuse them; what was recalled for this message, and the time, go with the
        prompt instead (context.turn_context)."""
        instructions = [agent.instructions or f"You are {agent.name}."]
        about_user = profile.context_for(agent)
        if about_user:
            instructions.append(about_user)
        if thread_id and not as_worker and not step:
            with db.session() as s:
                thread = s.get(Thread, thread_id)
            if thread is not None and thread.huddle and huddles.is_member(thread, agent.id):
                note = huddles.roster_note(agent, thread)
                if note:
                    instructions.append(note)
        roster = team_roster(agent)
        if roster:
            instructions.append(roster)
        if step:
            instructions.append(nextactions.STEP_RULES)
        elif as_worker:
            instructions.append(
                "You are working on a task delegated by another agent. Do the work, then "
                "return a WorkResult. If you cannot finish, return status 'failed' or "
                "'partial' and explain why in the summary. List in sources every page, "
                "document or file your findings rest on that you actually opened (exact URL, "
                "title, the date it shows, what it supports), so the delegator can check "
                "them without sending you back to find them.")
        toolsets = build_tool_toolsets(agent, wrap=self._with_approvals, chat=thread_id)
        mcp_count = len(toolsets)  # the first ones are your tool servers; the rest are Agent HQ's
        if toolsets:
            instructions.append(APPROVAL_NOTE)
        if any(desk for _, desk in toolsets):
            instructions.append(DESKTOP_RULES)
            toolsets.append((self._handoff_toolset(), None))
        if has_vision(agent):
            # The main model never gets screenshots: hide every screenshot tool on desktop
            # servers and give it look / locate / click_on instead.
            toolsets = [(ts.filtered(lambda ctx, td: not td.name.endswith("screenshot")) if desk else ts, desk)
                        for ts, desk in toolsets]
            instructions.append(VISION_RULES)
            toolsets.append((self._vision_toolset(), None))
        elif any(desk for _, desk in toolsets):
            instructions.append(NO_VISION_RULES)
        if has_fallback(agent) and not on_fallback:
            instructions.append(ESCALATE_RULES)
            toolsets.append((self._escalate_toolset(), None))
        if memory_on(agent):
            instructions.append(MEMORY_RULES)
            toolsets.append((self._memory_toolset(), None))
        if roster:
            toolsets.append((self._delegation_toolset(), None))
        if roster or subagents.mode_of(agent) != SubagentMode.off:
            toolsets.append((self._jobs_toolset(), None))
        if knowledge.has_knowledge(agent):
            instructions.append(knowledge.KNOWLEDGE_RULES)
            toolsets.append((self._knowledge_toolset(), None))
        learning = skills.mode_of(agent)
        if learning != LearningMode.off or skills.visible_to(agent):
            instructions.append(SKILL_INTRO + (("\n" + skills.PROPOSE_RULES)
                                               if learning != LearningMode.off else ""))
            toolsets.append((self._skills_toolset(learning), None))
        if learning != LearningMode.off and kprop.enabled():
            instructions.append(kprop.SUGGEST_RULES)
            toolsets.append((self._knowledge_suggest_toolset(), None))
        files_here = bool(thread_id) and att.has_any(thread_id)
        workbench = any(not desk for _, desk in toolsets[:mcp_count])
        on_desktop = any(desk for _, desk in toolsets[:mcp_count])
        can_see = bool(vision_ref(agent)[1]) or agent.sees_images
        instructions.append(att.rules(files_here, workbench, on_desktop, can_see, can_watch))
        instructions.append(WORK_RULES)
        instructions.append(scratchpad.RULES)
        toolsets.append((self._attachments_toolset(files_here, workbench, on_desktop, can_see, can_watch), None))
        toolsets.append((self._scratchpad_toolset(), None))
        script_targets: list = []  # filled once the toolsets are wrapped, below
        if agent.scripts_with_tools and keeps_files(agent):
            instructions.append(SCRIPT_RULES)
            toolsets.append((self._script_toolset(script_targets), None))
        mode = subagents.mode_of(agent)
        if mode != SubagentMode.off:
            instructions.append(subagent_rules(agent, mode))
            toolsets.append((self._subagent_toolset(mode), None))
        if as_worker and thread_id and workitems.goal_huddle(thread_id) is not None:
            # A team member working one of the goal's actions: it can ask in the huddle.
            instructions.append(workitems.ASK_RULES)
            toolsets.append((workitems.ask_toolset(self), None))
        if not as_worker and not step and thread_id:
            goal = workitems.goal_for_thread(thread_id)
            if goal is not None and goal.owner_agent_id == agent.id:
                instructions.append(workitems.GOAL_RULES)
                toolsets.append((workitems.goal_toolset(
                    self, team=workitems.team_size(agent) > 1,
                    sub_agents=mode != SubagentMode.off,
                    agents=bool(workitems.team_agents(agent))), None))
        if not agent.is_subagent:
            instructions.append(workitems.PROPOSE_RULES)
            toolsets.append((workitems.propose_toolset(self), None))
        if agent.can_alert and not agent.is_subagent:
            instructions.append(notifications.ALERT_RULES)
            toolsets.append((notifications.alert_toolset(self), None))
        if budgets.tool_applies(agent):
            instructions.append(budgets.BUDGET_RULES)
            toolsets.append((budgets.toolset(), None))
        if agent.is_subagent:
            instructions.append(SUBAGENT_SELF_RULES)
        # Tools on demand (app/tool_offer.py): rarely used tools are listed in load_tools
        # instead of being sent whole on every request.
        offer = tool_offer.Offer(recent=tool_offer.recent_tools(agent.id),
                                 named=tool_offer.named_in("\n\n".join(instructions)),
                                 working=as_worker or step)
        toolsets.append((tool_offer.toolset(), None))
        model = (build_model_for(agent.fallback_provider_id, agent.fallback_model,
                                 f"{agent.name} (fallback)")
                 if on_fallback else build_agent_model(agent))
        model = live_reply.watch(model, live)
        if not on_fallback:
            # Time the main model's requests: its speed is measured either way (and shows
            # on each request's trace span); with the Automatic time limit, each request
            # also gets the deadline that speed allows.
            model = speed.timed(model, redis=self.broker.r, provider_id=agent.provider_id,
                                model=agent.model, max_output_tokens=agent.max_output_tokens,
                                starting=agent.request_timeout_s,
                                enforce=bool(agent.request_timeout_auto),
                                fixed=None if agent.request_timeout_auto else agent.request_timeout_s)
        # Count each request as it finishes, for the Activity page (app/activity.py).
        model = activity.MeteredModel(model, redis=self.broker.r, agent_id=agent.id,
                                      agent_name=agent.name,
                                      # (In voice mode its own model is what takes over.)
                                      fallback=on_fallback and not spoken.is_talking(agent),
                                      model=(agent.fallback_model if on_fallback else agent.model) or "",
                                      provider_id=(agent.fallback_provider_id if on_fallback
                                                   else agent.provider_id))
        text = "\n\n".join(instructions)
        used = context.tokens(text)
        reserve = int(context.get_settings()["reserve_tokens"])
        # Within a run, older tool results are trimmed harder as it nears the window. The
        # reply needs room too: the server refuses prompt + max_tokens over its window.
        # (The fallback runs without the agent's output limit: see limit_settings.)
        room = context.reply_room(None if on_fallback else agent.max_output_tokens, window) if window else 0
        trimmer = context.make_trimmer(window - room - used - reserve if window else 0, fixed_tokens=used,
                                       window=window, shelf=(shelf := kept.Shelf()))
        # Times each model request, so a server error can be told apart from a cut-off.
        request_clock = RequestClock()
        progress = takestock.Progress(fresh_after, record,
                                      remind=remind_after if keeps_files(agent) else 0)

        async def process_history(ctx: RunContext[RunDeps], messages: list[ModelMessage]) -> list[ModelMessage]:
            request_clock.mark(messages)
            progress.request(ctx.usage.requests, messages)  # raises takestock.Stuck
            out = await asyncio.to_thread(trimmer, messages)  # a long history takes a while to measure
            # Before the model is told where the rest of a shortened result is.
            await shelf.save(self.broker.r, ctx.deps.thread_id, ctx.deps.agent_id)
            if request_budget:  # this run's last chance: tell it to wrap up near the limit
                out = with_budget_note(out, ctx.usage.requests, request_budget, budget_note)
            if note := progress.reminder():
                out = add_note(out, note)
            return out

        async def hear_user(ctx: RunContext[RunDeps], messages: list[ModelMessage]) -> list[ModelMessage]:
            """Add what you sent since the last model request (app/steering.py). A step of a
            plan leaves it: the plan takes it into account between steps."""
            if step or not messages or not isinstance(messages[-1], ModelRequest):
                return messages
            got = await self._take_messages(agent, ctx.deps)
            if not got:
                return messages
            ctx.deps.heard.extend(got)
            files = [a for m in got for a in m["attachments"]]
            said = self._user_input(agent, steering.note(got),
                                    dataclasses.replace(ctx.deps, attachment_ids=files))
            last = messages[-1]
            return [*messages[:-1], dataclasses.replace(last, parts=[*last.parts, UserPromptPart(said)])]
        shared = resources.shared_desktops([desk for _, desk in toolsets if desk])
        observed = [ObservedToolset(t, agent_name=agent.name, broker=self.broker, desktop_server_id=desk,
                                    lease_resource_id=shared.get(desk) if desk else None,
                                    source="mcp" if i < mcp_count else "internal", progress=progress)
                    for i, (t, desk) in enumerate(toolsets)]
        script_targets[:] = [(getattr(t, "ahq_server", None), observed[i], getattr(t, "ahq_renamed", {}))
                             for i, (t, _) in enumerate(toolsets[:mcp_count])]
        built = Agent(
            model,
            name=agent.name,
            instructions=text,
            deps_type=RunDeps,
            # Delegated agents should hand in a WorkResult, but small models often just write
            # their answer as text; accept that too rather than throwing the work away.
            output_type=[WorkResult, str] if as_worker or step else str,
            retries=3,  # a malformed tool call or result gets a few tries, not one
            capabilities=[ProcessHistory(process_history), ProcessHistory(hear_user), PrepareTools(tool_offer.prepare(offer))],
            # The agent's thinking level, translated for its model (app/thinking.py).
            model_settings=model_settings,
            toolsets=observed,
        )
        built.ahq_instruction_tokens = used  # for fitting the history around them
        built.ahq_reply_room = room
        built.ahq_request_clock = request_clock

        @built.output_validator
        async def keep_working(ctx: RunContext[RunDeps], output):
            # Small models often narrate the next step and stop. Push back a couple of times
            # so the turn carries on instead of ending on a promise.
            if isinstance(output, str) and ctx.retry < MAX_CONTINUE_NUDGES:
                last = ctx.messages[-1] if ctx.messages else None
                if isinstance(last, ModelResponse) and last.finish_reason == "length":
                    raise ModelRetry(TRUNCATED_NUDGE)
                if announces_unstarted_work(output):
                    raise ModelRetry(CONTINUE_NUDGE)
                if nudge := file_link_nudge(output, ctx.messages):
                    raise ModelRetry(nudge)
                if (files := untested_changes(ctx.messages)) and not _SAYS_UNTESTED.search(output):
                    raise ModelRetry(UNTESTED_NUDGE.format(files=", ".join(files[:5])))
            if (step and ctx.deps.step_task and ctx.retry < MAX_CONTINUE_NUDGES
                    and getattr(output, "status", "done") == "done"
                    and (nudge := unseen_check(
                        ctx.deps.step_task, output if isinstance(output, str) else f"{output.summary}\n{output.details}",
                        looked=ctx.deps.looked, can_see=can_see))):
                ctx.deps.looked = True  # once
                raise ModelRetry(nudge)
            # Last, when the files are final. Not after a step: the reply that follows the
            # steps is what hands the files over.
            deps = ctx.deps
            if (not step and deps.replay is None and not deps.readme_sent_back and not deps.wrapping_up
                    and ctx.retry < MAX_CONTINUE_NUDGES
                    and (nudge := readme_check.nudge(deps.thread_id, deps.job_id))):
                deps.readme_sent_back = True
                raise ModelRetry(nudge + UNSEEN)
            # Then what it says, against its notes and what it read. Steps are left alone:
            # their results are part of what the reply is checked with.
            if (not step and deps.replay is None and settings.check_replies and not deps.reply_checked
                    and not deps.wrapping_up and ctx.retry < MAX_CONTINUE_NUDGES
                    and (nudge := await self._check_reply(agent, output, ctx.messages, deps, asked=ctx.prompt))):
                raise ModelRetry(nudge + UNSEEN)
            return output

        return built

    async def run_agent(self, agent: AgentDef, prompt: str, deps: RunDeps, *,
                        history: list | None = None, as_worker: bool = False, step: bool = False,
                        think: str | None = None, carry: list | None = None, cut_to_plan: bool = False,
                        split=None):
        """Run the agent (see _run_agent), then let go of any shared desktop this run took.
        `think` replaces the agent's thinking level for this run (its fallback included).
        `carry`: the transcript of a run that was interrupted, to go on from instead of
        starting with the prompt. `cut_to_plan`: raise Interrupted when cut off, as a step
        does, rather than going on with the message. `split`: asked, when the run would start
        fresh, for the smaller steps to raise as nextactions.Split instead (_split_step)."""
        try:
            return await self._run_agent(agent, prompt, deps, history=history, as_worker=as_worker,
                                         step=step, think=think, carry=carry, cut_to_plan=cut_to_plan,
                                         split=split)
        finally:
            if deps.replay is None:
                shared = resources.shared_desktops([srv.id for srv in desktop_servers(agent)])
                for res_id in set(shared.values()):
                    try:
                        await resources.release_lease(self.broker.r, res_id, deps.job_id)
                    except Exception as e:  # it expires by itself anyway
                        log.warning("couldn't release shared desktop %s: %s", res_id, e)

    async def _run_agent(self, agent: AgentDef, prompt: str, deps: RunDeps, *,
                         history: list | None = None, as_worker: bool = False, step: bool = False,
                         think: str | None = None, carry: list | None = None, cut_to_plan: bool = False,
                         split=None):
        """Run on the agent's model; on failure or escalation, rerun on its fallback model.

        Every run is written to the usage ledger. Sub-agents run under their caps: a limit
        on model requests and a time limit.
        """
        asked = huddles.own_message(nextactions.recall_text(prompt))
        recalled = await self._recall(agent, asked, deps)
        excerpts = await self._knowledge_recall(agent, asked, deps)
        try:
            skills_block = skills.listing(await skills.relevant(agent, asked))
        except Exception as e:  # skills must never stop the agent from working
            log.warning("skill listing failed: %s", e)
            skills_block = ""
        servers = agent_tool_servers(agent)
        await self.broker.publish(deps.thread_id, "agent_tools", agent=agent.name, agent_id=agent.id,
                                  servers=[s.name for s in servers], depth=deps.depth,
                                  subagent=agent.is_subagent)
        # A run's model requests: the agent's own limit, else PydanticAI's default. The retry
        # with less thinking and the fallback each get the same budget again.
        run_kw: dict[str, Any] = {"usage_limits": UsageLimits(
            request_limit=int(agent.max_requests or DEFAULT_REQUEST_LIMIT))}
        minutes = None
        if agent.is_subagent:
            caps = agent.subagent_limits or {}
            run_kw["usage_limits"] = UsageLimits(request_limit=int(caps.get("max_requests") or 25))
            minutes = float(caps.get("max_minutes") or 10)
        cap = minutes or 0.0  # as it was set: what's left of it shrinks with each interruption

        progress: list = []  # what the main model did before it failed, for the fallback
        in_flight: list[int | None] = [None]  # tokens the failed request had written, if known

        # What the agent you're chatting with writes shows in the chat as it's written.
        live = None
        in_huddle: Thread | None = None  # the huddle it's heard in (voice mode)
        if deps.voice:
            with db.session() as s:
                t = s.get(Thread, deps.thread_id)
            in_huddle = t if t is not None and t.huddle and len(huddles.members(t)) > 1 else None
        if deps.job_id and not (deps.depth or as_worker or step or deps.replay):
            who = {"thread_id": deps.thread_id, "agent_id": agent.id, "job_id": deps.job_id}
            if deps.voice and deps.job_id not in self._speakers:
                voice, voice_model = speech_servers.choose(agent.voice, agent.voice_model)
                self._speakers[deps.job_id] = spoken.Speaker(
                    self.broker, **who, voice=voice, model=voice_model,
                    intro=f"{agent.name} here." if in_huddle and huddles.shares_voice(in_huddle, agent) else "")
            live = live_reply.LiveReply(self.broker, **who, speaker=self._speakers.get(deps.job_id))

        run_think = think
        # Taking stock and starting fresh (app/takestock.py) on the main model: for going round
        # in circles while there are starts left, and once for running out of requests. Not for
        # a sub-agent, whose short budget its delegator set, nor in a test run.
        record = takestock.Record()
        task = prompt  # what a run that starts over is given
        starts_left = (takestock.MAX_STARTS if not agent.is_subagent and deps.replay is None
                       and takestock.after(agent) > 0 else 0)
        was_spent = False  # it has had its fresh start for running out of requests

        async def attempt(on_fallback: bool, text: str | None, resume: list | None = None,
                          think: str | None = None, limits: UsageLimits | None = None):
            """One run on the main or fallback model. Cut off by Send now, it carries on, on
            the same model, with your message added; a next action, and the reply written from
            them, leave that to the plan."""
            nonlocal minutes
            began, deadline = asyncio.get_running_loop().time(), minutes or 0.0
            while True:
                try:
                    return await attempt_once(on_fallback, text, resume, think, limits)
                except interrupt.Interrupted as cut:
                    if step or cut_to_plan:
                        raise
                    if minutes:  # a sub-agent's limits are for the whole task, interrupted or not
                        minutes = max(1.0, deadline - (asyncio.get_running_loop().time() - began) / 60)
                        used = sum(1 for m in cut.messages if isinstance(m, ModelResponse))
                        limits = UsageLimits(request_limit=max(3, run_kw["usage_limits"].request_limit - used))
                    got = await self._take_messages(agent, deps, where="interrupted")
                    deps.heard.extend(got)
                    text, resume = None, self._carry_on(agent, deps, cut.messages, got)

        async def attempt_once(on_fallback: bool, text: str | None, resume: list | None,
                               think: str | None, limits: UsageLimits | None):
            nonlocal history
            think = think if think is not None else run_think
            if resume is None and text is not None and deps.heard:
                # Starting over: the transcript that held these is gone.
                text = f"{text}\n\n{steering.note(deps.heard)}"
            kw = {**run_kw, "usage_limits": limits} if limits else run_kw
            # Warn near the limit when running out would end the turn or bring in the fallback:
            # not when a fresh start comes next, nor in a sub-agent, whose delegator decides.
            before_fallback = has_fallback(agent) and not on_fallback
            budget = (kw["usage_limits"].request_limit
                      if not limits and not agent.is_subagent
                      and not (before_fallback and starts_left and not was_spent) else None)
            pid, model = ((agent.fallback_provider_id, agent.fallback_model) if on_fallback
                          else (agent.provider_id, agent.model))
            started = asyncio.get_running_loop().time()
            usage, ok = None, False
            pa_agent = None
            try:
                window, _ = await context.window_for(agent, on_fallback=on_fallback)
                pa_agent = self.build_agent(agent, as_worker=as_worker, on_fallback=on_fallback,
                                            window=window,
                                            thread_id=deps.thread_id,
                                            model_settings=(ModelSettings(**{
                                                **(await thinking.settings_for(
                                                    agent, on_fallback=on_fallback, override=think) or {}),
                                                **limit_settings(agent, on_fallback=on_fallback, timed=not on_fallback)}) or None),
                                            request_budget=budget, step=step,
                                            can_watch=await video.watcher(agent) is not None,
                                            budget_note=HANDOVER_NOTE if before_fallback else BUDGET_NOTE,
                                            remind_after=0 if on_fallback else takestock.after(agent),
                                            fresh_after=(takestock.after(agent)
                                                         if starts_left and not on_fallback else 0),
                                            record=record if starts_left and not on_fallback else None,
                                            live=live)
                if text is not None:  # a transcript carried on from has its own already
                    text = context.turn_context(recalled, excerpts, skills_block, clock.instructions(),
                                                spoken.NOTE if deps.voice else "",
                                                spoken.HUDDLE_NOTE if in_huddle else "") + text
                start = resume if resume is not None else history
                start = await self._fit_history(agent, pa_agent, start, window, text or "", deps)
                if resume is None:
                    history = start
                coro = pa_agent.run(self._user_input(agent, text, deps) if text is not None else None,
                                    deps=deps, message_history=start,
                                    conversation_id=deps.thread_id, **kw)
                with capture_run_messages() as captured:
                    if deps.watcher is not None:
                        coro = deps.watcher.run(coro, captured)
                    try:
                        result = await (asyncio.wait_for(coro, minutes * 60) if minutes else coro)
                    except asyncio.TimeoutError:
                        progress[:] = captured
                        raise RuntimeError(f"stopped at its {cap:g}-minute limit") from None
                    except Exception:
                        progress[:] = captured
                        timer = getattr(pa_agent, "ahq_request_clock", None)
                        in_flight[0] = timer.tokens_in_flight() if timer else None
                        raise
                usage, ok = result.usage, True
                # Images were for this run; the saved history keeps a placeholder instead.
                return result.output, context.drop_turn_context(att.strip_images(result.all_messages()))
            finally:
                subagents.record_usage(agent, provider_id=pid, model=model, usage=usage,
                                       seconds=asyncio.get_running_loop().time() - started, ok=ok,
                                       job_id=deps.job_id, thread_id=deps.thread_id)

        def resume_from(note: str) -> tuple[str | None, list | None]:
            """Carry on from the failed run's last complete step, with a note to the model."""
            resume = _resume_point(att.strip_images(progress))
            if resume and isinstance(resume[-1], ModelRequest):
                last = resume[-1]
                resume[-1] = dataclasses.replace(last, parts=[*last.parts, UserPromptPart(note)])
                return None, resume
            return f"{task}\n\n{note}", None

        async def start_fresh(error: Exception) -> bool:
            """Going round in circles, or out of requests with only the fallback left: sum up,
            and set `task` to the same request with what was found, for a run on the same
            model with a clean context. False when this isn't such a case. (Out of requests
            without a fallback, the run wraps up: the limit is yours.)"""
            nonlocal task, starts_left, was_spent
            stuck = _find_exc(error, takestock.Stuck)
            spent = has_fallback(agent) and _find_exc(error, UsageLimitExceeded) is not None
            if not starts_left or not (stuck is not None or (spent and not was_spent)):
                return False
            starts_left -= 1
            was_spent = was_spent or stuck is None
            if progress[len(history or []):]:
                record.add(progress)  # its last response, if it ran out of requests
            done = att.strip_images(record.messages)
            made = sum(isinstance(m, ModelResponse) for m in done)
            because = takestock.why(stuck)
            await self.save_message(
                deps.thread_id, Role.event,
                f"{agent.name} made {made} model requests {because}. It's taking stock, then "
                + ("splitting this step into smaller ones, or starting it" if split else
                   f"starting {'this step' if step else 'again'}")
                + " fresh on the same model with what it found.",
                agent_id=agent.id, kind="fresh_start", requests=made, stuck=stuck is not None)
            window, _ = await context.window_for(agent)
            room = int((window or 16_384) * takestock.SHARE_OF_WINDOW * 3)
            try:
                said = await self._ask_planner(
                    agent, takestock.RULES.format(name=agent.name, n=made, why=because),
                    f"The task:\n{_brief(prompt, 6000)}\n\nThe log of your run:\n{takestock.digest(done, room)}",
                    deps, "taking stock")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # what it did is still worth having
                log.warning("%s couldn't take stock: %s", agent.name, e)
                said = ""
            did = handover_brief(done)
            if split is not None and (pieces := await split(made, because, did, said)):
                raise nextactions.Split(pieces, made, f"{did}{takestock.findings(said)}")
            task = f"{prompt}\n\n" + takestock.note(made, because, did, said)
            return True

        async def wrap_up(on_fallback: bool, error: Exception):
            """Out of requests: a few more to send the files and report, instead of an error."""
            if agent.is_subagent or _find_exc(error, UsageLimitExceeded) is None:
                raise error
            limit = run_kw["usage_limits"].request_limit
            await self.save_message(
                deps.thread_id, Role.event,
                f"{agent.name} used all {limit} of its model requests for this run; asking it to "
                f"send its files and report where it got to.", agent_id=agent.id, kind="wrap_up")
            text, resume = resume_from(WRAP_UP_NOTE)
            deps.wrapping_up = True
            try:
                return await attempt(on_fallback, text, resume,
                                     limits=UsageLimits(request_limit=WRAP_UP_REQUESTS))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("wrap-up after the request limit failed: %s", e)
                raise error from None

        async def on_main_model(text: str | None, resume: list | None):
            """A run on the main model, with the retries that stay on it."""
            try:
                return await attempt(False, text, resume)
            except asyncio.CancelledError:
                raise
            except Exception as first:
                # A server error from a model with an output limit: a tool call cut off at
                # that limit, or one the server couldn't parse. How long the request ran
                # tells them apart; say which, and try again on the same model: up to
                # MAX_MALFORMED_RETRIES times for unreadable calls, once for cut-off ones.
                err: Exception = first
                # The model server went away (a crash, a restart): wait for it, then carry on
                # from the last complete step on the same model.
                restarts = 0
                # (In voice mode you're waiting, and its own model can answer.)
                while server_down(err) and restarts < MAX_SERVER_RESTARTS and not spoken.is_talking(agent):
                    restarts += 1
                    waited = await wait_for_model_server(agent.provider_id)
                    if waited is None:
                        break
                    target = describe_model(agent.provider_id, agent.model)
                    await self.save_message(
                        deps.thread_id, Role.event,
                        f"{agent.name}'s model server ({target}) went down mid-request and was back "
                        f"after {waited:.0f}s; carrying on from the last complete step on the same "
                        f"model.", agent_id=agent.id, kind="server_restart", waited=round(waited))
                    text, resume = resume_from(SERVER_BACK_NOTE)
                    try:
                        return await attempt(False, text, resume)
                    except asyncio.CancelledError:
                        raise
                    except Exception as again:
                        err = again
                tries = {"cut_off": 0, "malformed": 0}
                while agent.max_output_tokens and server_failed(err) and ran_out(err) is None:
                    limit = int(agent.max_output_tokens)
                    est = in_flight[0]
                    cause = server_error_cause(est, limit)
                    kind = "cut_off" if cause == "cut_off" else "malformed"  # unclear: a slip too
                    tries[kind] += 1
                    allowed = MAX_CUT_OFF_RETRIES if kind == "cut_off" else MAX_MALFORMED_RETRIES
                    if tries[kind] > allowed:
                        raise err
                    tool = unreadable_tool(err)
                    of = f" (retry {tries[kind]} of {allowed})" if allowed > 1 else ""
                    if cause == "cut_off":
                        event = (f"{agent.name}'s model answered with a server error after about "
                                 f"{est:,} tokens, most likely a tool call cut off at its {limit:,}-token "
                                 f"output limit; trying again on the same model, writing in smaller parts.")
                        note = CUT_OFF_NOTE.format(limit=limit)
                    elif cause == "malformed":
                        event = (f"{agent.name}'s model answered with a server error after about "
                                 f"{est:,} tokens, well under its {limit:,}-token output limit, so most "
                                 f"likely a malformed {tool or 'tool'} call; trying again on the same "
                                 f"model{of}.")
                        note = MALFORMED_NOTE.format(tokens=est, limit=limit, tool=tool or "tool")
                    else:
                        event = (f"{agent.name}'s model answered with a server error: a tool call cut "
                                 f"off at its {limit:,}-token output limit or one the server couldn't "
                                 f"parse; trying again on the same model{of}.")
                        note = UNCLEAR_NOTE.format(limit=limit)
                    if kind == "malformed" and tries[kind] >= 2:
                        note += SHELL_CODE_NOTE.format(nth={2: "second", 3: "third"}.get(tries[kind], "again"))
                    await self.save_message(deps.thread_id, Role.event, event, agent_id=agent.id,
                                            kind="cut_off_retry", cause=cause, tokens=est,
                                            retry=tries[kind], tool=tool)
                    text, resume = resume_from(note)
                    try:
                        return await attempt(False, text, resume)
                    except asyncio.CancelledError:
                        raise
                    except Exception as again:
                        err = again
                # The server refused a prompt too long for its window, and said how long
                # that is: learn it, so the trim fits the real window, and try once more on
                # the same model, where trimming now has room to work.
                limit = context.overflow_limit(err)
                if limit is not None:
                    used_window, _ = await context.window_for(agent)
                    if limit < used_window:
                        saved = context.remember_window(agent.provider_id, agent.model, limit)
                        where = (f" Saved as {agent.model}'s context window on the {saved} provider "
                                 f"(Models page)." if saved else "")
                        event = (f"{agent.name}'s model server holds {limit:,} tokens for {agent.model}, not "
                                 f"the {used_window:,} Agent HQ was planning for, and refused a request that "
                                 f"didn't fit. Trimming to {limit:,} and trying again on the same model.{where}")
                    else:
                        # The window was right, but the history couldn't be trimmed enough
                        # (seen 2026-12-07: 166 small tool calls). The trim now drops the
                        # oldest exchanges when shortening isn't enough: try once more.
                        event = (f"{agent.name}'s request was too long for its {limit:,}-token context "
                                 f"window; dropping its oldest tool calls and trying again on the same model.")
                    await self.save_message(deps.thread_id, Role.event, event, agent_id=agent.id,
                                            kind="context_learned", window=limit)
                    text, resume = resume_from(CONTEXT_OVERFLOW_NOTE)
                    try:
                        return await attempt(False, text, resume)
                    except asyncio.CancelledError:
                        raise
                    except Exception as again:
                        err = again
                # A local model that thought itself past its output or time limit usually
                # does fine with less thinking: try that once before paying for the fallback.
                why = ran_out(err)
                level = (run_think or agent.thinking or "").lower()
                if why is None or level == "off":
                    raise err
                # Already thinking as little as it can, it still gets the one more try, with the
                # note alone: one long thought isn't a reason to change models (seen 2026-12-19).
                less = level not in ("minimal", "low")
                await self.save_message(
                    deps.thread_id, Role.event,
                    f"{agent.name} stopped because {why}; trying again on the same model"
                    f"{' with less thinking' if less else ', told to act sooner'}.", agent_id=agent.id, kind="think_less")
                text, resume = resume_from(
                    f"[Your last attempt stopped because {why}. Think briefly and act: take the "
                    "next step with a tool call.]")
                return await attempt(False, text, resume, think="less" if less else None)

        try:
            text, resume = (None, carry) if carry else (prompt, None)
            while True:
                try:
                    return await on_main_model(text, resume)
                except asyncio.CancelledError:
                    raise
                except Exception as err:
                    # Going round in circles, or out of requests: a fresh start on the same
                    # model comes before the fallback.
                    if not await start_fresh(err):
                        raise
                text, resume = task, None
        except asyncio.CancelledError:
            raise
        except BaseException as e:
            if not isinstance(e, Exception):
                raise
            # A tool server that is down: report it by name, and don't try the fallback
            # model, which can't fix it.
            down = _find_exc(e, ToolServerUnreachable)
            if down is not None and not _find_exc(e, Escalation):
                raise down
            if not has_fallback(agent):
                return await wrap_up(False, e)
            deps.took_over = True
            talking = spoken.is_talking(agent)
            if talking:
                run_think = None  # it was asked because this needs thought, or it's all there is
            esc = _find_exc(e, Escalation)
            reason = f"escalated: {esc.reason}" if esc else f"{type(e).__name__}: {e}"
            target = describe_model(agent.fallback_provider_id, agent.fallback_model)
            await self.broker.publish(deps.thread_id, "model_fallback", agent=agent.name,
                                      agent_id=agent.id, to_model=target, reason=reason[:300],
                                      depth=deps.depth)
            await self.save_message(deps.thread_id, Role.event,
                                    f"{agent.name} switched to its {'main' if talking else 'fallback'} model {target} ({reason[:300]})",
                                    agent_id=agent.id, kind="model_fallback")
            done = att.strip_images(progress)[len(history or []):]
            if len(turn_tool_calls(done)) > FRESH_START_AFTER_TOOL_CALLS:
                # A long failed run: its transcript is mostly trimmed re-reads. Start the
                # fallback on the request itself, with a brief of what was done.
                note = (f"[A smaller model worked on this first and stopped: {reason[:500]}. "
                        "You're starting fresh rather than from its long transcript. What it did:\n"
                        f"{handover_brief(done)}\n"
                        "Any files it wrote are still on your workbench. List them, then read each "
                        "one you need once, in full, before changing anything; keep what works and "
                        "fix or redo the rest. Finish the task yourself with your tools. Don't stop "
                        "just to report what it got wrong; stop only when the task is done, you are "
                        "blocked, or you need the user to decide something.]")
                try:
                    return await attempt(True, f"{prompt}\n\n{note}", None)
                except asyncio.CancelledError:
                    raise
                except Exception as last:
                    return await wrap_up(True, last)
            note = (f"[A smaller model attempted this first and stopped: {reason[:500]}. "
                    "Its work so far is above, and any files it wrote are still there. "
                    "Take over from where it stopped and finish the task yourself with your "
                    "tools. Its work may be incomplete or wrong: fix or redo what you need to. "
                    "Don't stop just to report what it got wrong; stop only when the task is "
                    "done, you are blocked, or you need the user to decide something.]")
            text, resume = resume_from(note)
            try:
                return await attempt(True, text, resume)
            except asyncio.CancelledError:
                raise
            except Exception as last:
                return await wrap_up(True, last)

    # ------------------------------------------------------------ next actions

    async def run_with_plan(self, agent: AgentDef, prompt: str, deps: RunDeps, *,
                            history: list | None = None, as_worker: bool = False,
                            job: Job | None = None):
        """Run a turn or delegated task, as next actions when it needs several steps
        (app/nextactions.py): plan, work each step as its own focused run, then write the
        reply from the results. Anything else, or a plan that can't be made, runs as one
        run (run_agent). Returns what run_agent returns.

        A job picked up again after its worker died or was restarted (a deploy) carries on
        with the plan it already has, from the step that was interrupted."""
        plan = await self._resumable_plan(job, agent, deps)
        # An earlier attempt at this job (its worker died) may have taken messages from you.
        taken = ([steering.entry(r) for r in steering.picked_up(job.id)]
                 if job is not None and job.attempts > 1 and deps.replay is None else [])
        deps.attachment_ids.extend(a for m in taken for a in m["attachments"]
                                   if a not in deps.attachment_ids)
        if plan is not None:
            have = {m["id"] for m in plan.get("messages") or []}
            plan["messages"] = [*(plan.get("messages") or []), *(m for m in taken if m["id"] not in have)]
            nextactions.resume(plan)
            for page in plan.get("opened") or []:
                opened.add(deps.opened, page)
            await self._save_plan(plan)
            at = nextactions.next_step(plan)
            where = (f"at step {at['n']} of {len(plan['steps'])}" if at
                     else "with the reply")
            await self.save_message(
                deps.thread_id, Role.event,
                f"{agent.name} picked up its next actions where it left off, {where}.",
                agent_id=agent.id, kind="next_actions_resumed", job_id=job.id, depth=deps.depth)
        else:
            nested = bool(job and (job.meta or {}).get("from_step"))
            # Already a step of someone's plan, for an agent you set to work those as one run
            # (Settings → Agents): its planner isn't asked. Yours to set per agent, not
            # assumed from its tools: seen 2026-12-15, a browsing agent still split "check
            # these three pages" into a step per page, but another agent with a desktop may
            # well need to plan what it's handed.
            one_run = nested and getattr(agent, "from_plan", "decide") == "one_run"
            if one_run or not nextactions.wants_plan(agent, job, prompt, replay=deps.replay):
                deps.heard.extend(taken)
                return await self.run_agent(agent, prompt, deps, history=history, as_worker=as_worker,
                                            think=spoken.think_less(agent.thinking) if deps.voice else None)
            try:
                asked = f"{prompt}\n\n{steering.note(taken)}" if taken else prompt
                draft = await self._draft_plan(agent, asked, history, deps, nested=nested)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # planning is an optimisation: never fail the request over it
                log.warning("next actions: %s couldn't plan job %s: %s", agent.name, deps.job_id, e)
                draft = None
            if draft is None:
                deps.heard.extend(taken)
                return await self.run_agent(agent, prompt, deps, history=history, as_worker=as_worker)
            plan = nextactions.new_plan(job=job, agent=agent, draft=draft, depth=deps.depth)
            if taken:
                plan["messages"] = [{**m, "weighed": True} for m in taken]
            await self._save_plan(plan)
            await self.save_message(
                deps.thread_id, Role.event,
                f"{agent.name} broke this into {len(plan['steps'])} next actions.",
                agent_id=agent.id, kind="next_actions", job_id=job.id, depth=deps.depth)
        try:
            cut: interrupt.Interrupted | None = None
            while True:
                said, changes = len(plan.get("messages") or []), plan.get("redirected", 0)
                await self._work_plan(agent, plan, prompt, deps, as_worker, interrupted=cut is not None)
                # You interrupted the reply, and no steps came of it: go on writing it.
                carry = (self._carry_on(agent, deps, cut.messages, plan["messages"][said:] if plan.get("messages") else [])
                         if cut is not None and plan.get("redirected", 0) == changes else None)
                plan["status"] = "writing"
                await self._save_plan(plan)
                sent = [f"{a.name} ({att.ref(a.id)}, {att.human_size(a.size)})"
                        for a in att.made_by_job(job.id)]
                notes = await self._notes(job.id, deps)
                window, _ = await context.window_for(agent)
                try:
                    out = await self.run_agent(agent, nextactions.final_prompt(prompt, plan, worker=as_worker,
                                                                               files=sent, notes=notes,
                                                                               room=nextactions.final_room(window)),
                                               deps, history=history, as_worker=as_worker, carry=carry,
                                               cut_to_plan=True)
                    break
                except interrupt.Interrupted as e:
                    cut, plan["status"] = e, "working"
            if as_worker:
                out = self._with_plan_sources(out, plan)
            plan["status"] = nextactions.outcome(plan)
            return out
        except asyncio.CancelledError:
            # You pressed Stop, or the worker is shutting down (a deploy, a restart). Only a
            # Stop ends the plan; otherwise it's left to resume on the worker that picks
            # the job up again.
            stopped = False
            with contextlib.suppress(Exception, asyncio.CancelledError):
                stopped = await asyncio.shield(self._stop_pending(job.id))
            if stopped:
                nextactions.skip_remaining(plan, "stopped")
                plan["status"] = "stopped"
            else:
                nextactions.interrupt(plan)
            raise
        except Exception:
            nextactions.skip_remaining(plan, "stopped")
            plan["status"] = "failed"
            raise
        finally:
            # Shielded: a stopped or interrupted turn still records where it got to. An
            # interrupted plan keeps the running expiry, so it's still there to resume.
            ttl = None if plan["status"] == "interrupted" else nextactions.finished_ttl()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.shield(self._save_plan(plan, ttl=ttl))
            if plan["status"] != "interrupted":  # finished: keep it after Valkey's copy expires
                try:
                    nextactions.keep(plan)
                except Exception as e:
                    log.warning("next actions: couldn't keep the plan of job %s: %s",
                                plan.get("job_id"), e)

    async def _resumable_plan(self, job: Job | None, agent: AgentDef, deps: RunDeps) -> dict | None:
        """This job's plan, if an earlier attempt at it left one unfinished."""
        if job is None or deps.replay is not None or job.attempts < 2:
            return None
        try:
            plan = await nextactions.load(self.broker.r, job.id)
        except Exception as e:
            log.warning("next actions: couldn't read the plan of job %s: %s", job.id, e)
            return None
        if plan and plan.get("agent_id") == agent.id and plan.get("status") in nextactions.RESUMABLE:
            return plan
        return None

    def _step_width(self, agent: AgentDef, deps: RunDeps) -> int:
        """How many of a request's next actions may run at once: the agent's model's own slot
        limit on its provider, else AHQ_PLAN_MAX_PARALLEL, and
        never more than that. One at a time for an agent with a desktop (its steps share
        one browser and the job's desktop lease) and in test runs."""
        cap = max(1, settings.plan_max_parallel)
        if deps.replay is not None or cap == 1 or desktop_servers(agent):
            return 1
        try:
            with db.session() as s:
                provider = s.get(ModelProvider, agent.provider_id) if agent.provider_id else None
            limit = slots.limit_for(provider, agent.model or "") if provider else 0
        except Exception as e:  # no harm done: one at a time, as before
            log.warning("next actions: couldn't read %s's model slots: %s", agent.name, e)
            return 1
        return max(1, min(cap, limit or cap))

    def _carry_on(self, agent: AgentDef, deps: RunDeps, messages: list, got: list[dict],
                  more: str = "") -> list:
        """An interrupted run's transcript with the messages that interrupted it at the end."""
        files = [a for m in got for a in m["attachments"]]
        text = (steering.note(got, interrupted=True) if got else CARRY_ON) + more
        return interrupt.carry_on(att.strip_images(messages), self._user_input(
            agent, text, dataclasses.replace(deps, attachment_ids=files)))

    async def _work_plan(self, agent: AgentDef, plan: dict, prompt: str, deps: RunDeps,
                         as_worker: bool, *, interrupted: bool = False) -> None:
        """Work the plan's steps, replanning when one doesn't go to plan. Steps that don't
        wait on each other run side by side, up to the model's slots (_step_width), in
        waves: every ready step starts, then their results are taken in step order. Before
        each wave, and after the last, messages you sent meanwhile are taken into account.
        Send now cuts the running steps off for that; one that's kept goes on from its
        transcript. `interrupted`: it was the reply you cut off."""
        width = self._step_width(agent, deps)
        runs = 0
        batch: list[dict] = []    # the steps that just finished
        results: list[WorkResult] = []
        cuts: list[tuple[dict, interrupt.Interrupted]] = []  # and the ones cut off
        # (One that was too big is neither: its smaller steps are on the plan in its place.)
        while True:
            said = len(plan.get("messages") or [])
            weighed = await self._weigh_messages(agent, plan, batch, prompt, deps, interrupted=interrupted)
            interrupted = False
            if weighed == "stop":
                for job_id in list(deps.left_working):  # what the steps were waiting for
                    deps.left_working.discard(job_id)
                    await self.stop_job(job_id)
                break
            if weighed:
                runs = 0  # you changed the work: not replanning in circles
            else:
                nextactions.settle_cut(plan, "keep")
                if batch and not await self._after_wave(agent, plan, batch, results, deps):
                    break
            got = (plan.get("messages") or [])[said:]
            carry: dict[int, list] = {}  # the cut-off steps that go on, by number, from their transcripts
            for step, cut in cuts:
                if step["status"] == "pending" and any(step is s for s in plan["steps"]):
                    carry[step["n"]] = self._carry_on(
                        agent, deps, cut.messages, got,
                        f"\n[You're still on this step, {step['n']}. {step['title']}: finish it, as the plan "
                        f"now has it. Later steps see to the rest.\n{step.get('details') or ''}]")
            batch = nextactions.ready_steps(plan, width)
            if not batch:
                break
            runs += len(batch)
            if runs > settings.plan_max_steps * 2 + plan.get("split_steps", 0):  # replanning in circles: stop here
                plan["stopped_because"] = "too many steps for one request"
                nextactions.skip_remaining(plan)
                break
            for step in batch:
                step["status"], step["started_at"] = "running", nextactions._now()
            await self._save_plan(plan)
            if len(batch) == 1:
                ended = [await self._work_step(agent, plan, batch[0], prompt, deps, as_worker,
                                               carry=carry.get(batch[0]["n"]))]
            else:  # a TaskGroup: an error in one step stops the others, as Stop does
                async with asyncio.TaskGroup() as tg:
                    tasks = [tg.create_task(self._work_step(agent, plan, step, prompt, deps, as_worker,
                                                            carry=carry.get(step["n"])))
                             for step in batch]
                ended = [t.result() for t in tasks]
            cuts = []
            for step, res in zip(batch, ended):
                if isinstance(res, interrupt.Interrupted):
                    cuts.append((step, res))
                    step["status"] = "pending"
                    step["restarts"] = step.get("restarts", 0) + 1  # if it has to start over
                    step["cut_work"], step["cut"] = cut_brief(res)
            splits = [(s, r) for s, r in zip(batch, ended) if isinstance(r, nextactions.Split)]
            done = [(s, r) for s, r in zip(batch, ended) if isinstance(r, WorkResult)]
            batch, results = [s for s, _ in done], [r for _, r in done]
            for step, res in done:
                step["status"] = res.status
                step["summary"] = res.summary.strip()
                step["details"] = nextactions._clip(res.details, nextactions.CLIP_KEPT)
                # Never clipped: the final reply and the delegator need them whole.
                step["sources"] = nextactions.merge_sources(list(step.get("sources") or []),
                                                            res.sources)
                step["finished_at"] = nextactions._now()
            plan["opened"] = list(deps.opened)
            for step, res in splits:  # after the others are on the plan: this saves it
                why = f"because step {step['n']}, {step['title']}, was too big for one run"
                nextactions.split_step(plan, step, res)
                await self._plan_changed(agent, plan, deps, nextactions.change_note(agent.name, plan, why))
            await self._save_plan(plan)

    async def _weigh_messages(self, agent: AgentDef, plan: dict, batch: list[dict], prompt: str,
                              deps: RunDeps, *, interrupted: bool = False) -> str | None:
        """Between steps: take what you sent meanwhile and keep, rewrite or stop the steps
        that are left. This also covers how `batch`, the steps that just ran, went, so it
        stands in for _after_wave. None: nothing new; "keep": the steps stand; "steps": there
        are new ones; "stop": the plan ends here.

        A message is on the plan before it's weighed, so a worker that dies in between
        leaves it for the one that resumes the plan."""
        ahead = nextactions.next_step(plan)
        cut = next((s for s in plan["steps"] if s["status"] == "pending" and "cut" in s), None)
        if cut is not None or interrupted:
            got = await self._take_messages(agent, deps, step=cut["n"] if cut else None, where="interrupted")
        else:
            got = await self._take_messages(agent, deps, step=ahead["n"] if ahead else None,
                                            where="" if ahead else "reply")
        if got:
            plan["messages"] = [*(plan.get("messages") or []), *got]
        new = [m for m in plan.get("messages") or [] if not m.get("weighed")]
        if not new:
            return None
        await self._save_plan(plan)
        text = nextactions.message_prompt(plan, new, batch, huddles.own_message(prompt))
        change = await self._revise_plan(agent, plan, None, deps, asked=text)
        if "stop" in change:  # it would throw the rest of the plan away: make sure
            change = await self._revise_plan(
                agent, plan, None, deps, asked=text + nextactions.STOP_CHECK.format(why=change["stop"]))
        for m in new:
            m["weighed"] = True
        steps = nextactions.resolve(plan, change.get("steps") or [])
        decision = "stop" if "stop" in change else "steps" if steps else "keep"
        replaced = nextactions.settle_cut(plan, decision, [s["goes_on"] for s in steps if "goes_on" in s])
        if decision == "stop":
            plan["stopped_because"] = change["stop"]
            nextactions.skip_remaining(plan)
            await self._plan_changed(agent, plan, deps, f"{agent.name} ended the plan after your message: "
                                                        f"{change['stop']}")
        elif decision == "steps":
            nextactions.replace_remaining(plan, steps, asked=True)
            plan["brief"] = change.get("brief") or plan["brief"]  # later steps start from it
            plan["stopped_because"] = ""  # if it had: it's going again
            await self._plan_changed(agent, plan, deps, nextactions.change_note(
                agent.name, plan, "after your message", replaced=replaced))
        await self._save_plan(plan)
        return decision

    async def _plan_changed(self, agent: AgentDef, plan: dict, deps: RunDeps, note: str) -> None:
        """Say in the conversation that a plan's remaining steps changed, as it says when the
        plan is made."""
        await self._save_plan(plan)
        await self.save_message(deps.thread_id, Role.event, note, agent_id=agent.id,
                                kind="next_actions_changed", job_id=plan["job_id"], depth=deps.depth)
        await self.broker.publish(deps.thread_id, "plan_revised", job_id=plan["job_id"],
                                  agent=agent.name, agent_id=agent.id, depth=deps.depth,
                                  steps=len(nextactions.active(plan)))

    async def _work_step(self, agent: AgentDef, plan: dict, step: dict, prompt: str,
                         deps: RunDeps, as_worker: bool, *,
                         carry: list | None = None) -> WorkResult | interrupt.Interrupted | nextactions.Split:
        """One next action, with one harder try when it doesn't finish. `carry`: it was
        interrupted and goes on from this transcript. Returns the Interrupted if you cut it
        off again, or the Split if it was too big."""
        sp = nextactions.step_prompt(plan, step, prompt)
        with step_span(plan, step, sp) as span:
            ctx = span.get_span_context()
            if ctx.is_valid:  # tracing on: where to find this step in Phoenix
                step["trace_id"] = format(ctx.trace_id, "032x")
            res = await self._run_step(agent, plan, step, sp, deps, as_worker, carry=carry,
                                       think=step.get("harder") if carry else None)
            if isinstance(res, interrupt.Interrupted):
                finish_step_span(span, "interrupted", "Interrupted by a message from you")
                return res
            if isinstance(res, nextactions.Split):
                finish_step_span(span, "split", f"Too big for one run: {res}")
                return res
            # A step that didn't finish gets one more try with more room to reason (the
            # planning level) before the plan is changed around it: most steps are
            # routine and run lighter, a hard one gets the reasoning it needs. Not after the
            # fallback worked on it: the agent's own model would do a stronger one's work over
            # (seen 2026-12-19, 25 minutes). The plan is changed around what it left, if needed.
            harder = None if step.get("took_over") else nextactions.harder_retry_level(agent)
            if res.status in ("failed", "partial") and harder and not step.get("harder"):
                step["harder"] = harder
                await self.save_message(
                    deps.thread_id, Role.event,
                    f"{agent.name}'s step {step['n']} ended {res.status}; trying it once more "
                    f"with {harder} reasoning.", agent_id=agent.id, kind="step_harder",
                    step=step["n"], level=harder)
                await self._save_plan(plan)
                res = await self._run_step(
                    agent, plan, step, sp + nextactions.HARDER_NOTE.format(
                        status=res.status, summary=_brief(res.summary.strip() or "(no summary)", 400)),
                    deps, as_worker, think=harder)
                if isinstance(res, interrupt.Interrupted):
                    finish_step_span(span, "interrupted", "Interrupted by a message from you")
                    return res
                if isinstance(res, nextactions.Split):
                    finish_step_span(span, "split", f"Too big for one run: {res}")
                    return res
            finish_step_span(span, res.status, res.summary)
        return res

    async def _after_wave(self, agent: AgentDef, plan: dict, batch: list[dict],
                          results: list[WorkResult], deps: RunDeps) -> bool:
        """Replan around the wave's results, in step order. False: the plan stops here."""
        for step, res in zip(batch, results):
            wants_change = nextactions.asks_for_change(f"{res.summary}\n{res.details}")
            if res.status == "done" and not wants_change:
                continue
            if plan["revisions"] >= settings.plan_max_revisions:
                if res.status == "failed":
                    plan["stopped_because"] = (f"step {step['n']} failed and the plan was already "
                                               f"revised {plan['revisions']} times")
                    nextactions.skip_remaining(plan)
                    await self._plan_changed(agent, plan, deps, f"{agent.name} stopped the plan: "
                                                                f"{plan['stopped_because']}.")
                    return False
                continue
            after = f"after step {step['n']}, {step['title']}" + (
                "" if res.status == "done" else f", ended {res.status}")
            change = await self._revise_plan(agent, plan, step, deps)
            if "stop" in change:
                plan["stopped_because"] = change["stop"]
                plan["revisions"] += 1
                nextactions.skip_remaining(plan)
                await self._plan_changed(agent, plan, deps,
                                         f"{agent.name} stopped the plan {after}: {change['stop']}")
                return False
            if steps := nextactions.resolve(plan, change.get("steps") or []):
                nextactions.replace_remaining(plan, steps)
                await self._plan_changed(agent, plan, deps, nextactions.change_note(agent.name, plan, after))
        return True

    @staticmethod
    def _with_plan_sources(out, plan: dict):
        """A delegated task's final WorkResult with every source its steps reported. The
        final run is asked to carry them, but a model writing a long result drops some (seen
        2026-12-13: a delegate's brief came back without the URLs its steps had opened, and
        its delegator sent the whole job back to be audited). The ones it gave come first."""
        found = nextactions.plan_sources(plan)
        if not found:
            return out
        output, rest = out
        result = as_work_result(output)
        merged = nextactions.merge_sources([x.model_dump() for x in result.sources], found)
        result.sources = [Source(**{k: v for k, v in x.items() if k in Source.model_fields})
                          for x in merged]
        return result, rest

    async def _run_step(self, agent: AgentDef, plan: dict, step: dict, text: str, deps: RunDeps,
                        as_worker: bool, think: str | None = None,
                        carry: list | None = None) -> WorkResult | interrupt.Interrupted | nextactions.Split:
        """One next action as its own run. A tool server that can't be reached (most likely
        being recreated by a deploy) gets a wait and another try before the step fails."""
        tries = 0

        async def split(requests: int, why: str, did: str, said: str) -> list[dict] | None:
            return await self._split_step(agent, plan, step, deps, requests, why, did, said)
        while True:
            try:
                # Its own RunDeps (the trace, notes and loaded tools still shared): steps
                # may run side by side, and work they delegate is marked from_step.
                own = dataclasses.replace(deps, in_step=True, looked=False, took_over=False,
                                          step_task=f"{step['title']}. {step.get('details') or ''}")
                out, _ = await self.run_agent(agent, text, own,
                                              history=None, as_worker=as_worker, step=True, think=think,
                                              carry=carry,
                                              split=split if nextactions.may_split(plan, step) else None)
                if own.took_over:
                    step["took_over"] = True
                return as_work_result(out)
            except (interrupt.Interrupted, nextactions.Split) as ended:
                return ended
            except asyncio.CancelledError:
                raise  # Stop or shutdown: run_with_plan decides what that means for the plan
            except Exception as e:  # the step failed (its fallback too, if it has one)
                down = _find_exc(e, ToolServerUnreachable)
                if down is not None and tries < nextactions.STEP_RETRIES:
                    # Most likely being recreated (a deploy): wait, then try this step
                    # again rather than failing it.
                    tries += 1
                    wait = nextactions.STEP_RETRY_WAIT * tries
                    await self.save_message(
                        deps.thread_id, Role.event,
                        f"{agent.name} couldn't reach {down.server} on step {step['n']}; trying "
                        f"the step again in {wait}s.", agent_id=agent.id, kind="step_retry")
                    await asyncio.sleep(wait)
                    step["restarts"] = step.get("restarts", 0) + 1
                    continue
                log.warning("next actions: step %s of job %s failed: %s", step["n"], deps.job_id, e)
                return WorkResult(status="failed", summary=f"This step hit an error: {_brief(str(e), 400)}")

    async def _notes(self, job_id: str | None, deps: RunDeps) -> str:
        """This job's scratch pad as text, "" when it has none."""
        if not job_id:
            return "\n".join(deps.pad)
        try:
            return "\n".join(f"{e['n']}. {e['text']}" for e in await scratchpad.notes(self.broker.r, job_id))
        except Exception as e:  # Valkey hiccup: the work goes on without them
            log.warning("couldn't read the notes of job %s: %s", job_id, e)
            return ""

    async def _check_reply(self, agent: AgentDef, output, messages: list[ModelMessage],
                           deps: RunDeps, *, asked: Any = None) -> str:
        """What to send back about a finished reply (or WorkResult), or "": claims that don't
        match the agent's notes and what it read, and web pages it links none of
        (app/reply_check.py). Once per job, whatever comes of it."""
        deps.reply_checked = True
        worker = isinstance(output, WorkResult)
        reply = f"{output.summary}\n\n{output.details}".strip() if worker else str(output)
        pages = [] if worker else reply_check.unlinked(reply, deps.opened)
        found = reply_check.weekdays(reply, clock.now().date())
        try:
            notes = await self._notes(deps.job_id, deps)
            if reply_check.worth_it(reply, deps.read, notes):
                await self.broker.publish(deps.thread_id, "checking", agent=agent.name, agent_id=agent.id,
                                          job_id=deps.job_id, depth=deps.depth)
                asked = context.without_turn_context(asked) if isinstance(asked, str) else next(
                    (context.without_turn_context(p.content) for m in messages for p in m.parts
                     if isinstance(p, UserPromptPart) and isinstance(p.content, str)), "")
                window, _ = await context.window_for(agent)
                read = list(deps.read)
                text = reply_check.prompt(nextactions.recall_text(asked), reply, read, notes, reply_check.room(window))

                async def check(level: str) -> str:
                    return (await self._ask_planner(
                        agent, reply_check.RULES, text, deps, "checking the reply", level=level,
                        timeout=reply_check.TIMEOUT, most=reply_check.MOST_TOKENS)).strip()
                try:
                    answer = await check(reply_check.LEVEL)
                except Exception as e:
                    if _find_exc(e, OutputTokenLimitExceeded) is None:
                        raise
                    # Cut off before it answered.
                    log.info("reply check: no answer for job %s (%s); asking without thinking", deps.job_id, e)
                    answer = ""
                answer = answer or await check("off")
                found += reply_check.findings(answer, reply, read, notes, reply_check.conversation(messages))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # never keep a finished reply from going out
            log.warning("reply check: couldn't check %s's reply for job %s: %s", agent.name, deps.job_id, e)
        if found:
            log.info("reply check: %s's reply for job %s: %d claim(s) sent back", agent.name, deps.job_id, len(found))
        return reply_check.nudge(found, pages)

    async def _planning_model(self, agent: AgentDef, level: str | None = None, most: int | None = None):
        """The agent's own main model, counted on the Activity page, at `level` or its planning
        level (plan_thinking, else high).

        It used to plan with less thinking than its steps ran with: Hi-Tech, set to high,
        planned at low (134 reasoning tokens on Basalt's qwen4 against high's 1,089), the
        opposite of what the setting was for. A plan is one short request that every step
        depends on, so it gets the most; the steps run at the agent's own level.

        `most`: tokens it may write, on a server of yours. Cloud models are quick at a low level,
        and ChatGPT's plan takes no limit."""
        model = activity.MeteredModel(build_agent_model(agent), redis=self.broker.r, agent_id=agent.id,
                                      agent_name=agent.name, model=agent.model or "",
                                      provider_id=agent.provider_id)
        merged = {**(await thinking.settings_for(agent, override=level or nextactions.plan_level(agent)) or {}),
                  **limit_settings(agent)}
        if most and thinking.runs_locally(agent.provider_id):
            merged["max_tokens"] = min(most, merged.get("max_tokens") or most)
        return model, (ModelSettings(**merged) if merged else None)

    async def _ask_planner(self, agent: AgentDef, rules: str, text: str, deps: RunDeps, what: str, *,
                           level: str | None = None, timeout: float | None = None,
                           most: int | None = None) -> str:
        """One request beside the agent's run, with no tools: plans, and the reply check."""
        model, model_settings = await self._planning_model(agent, level, most)
        planner = Agent(model, instructions=rules, name=f"{agent.name} ({what})",
                        model_settings=model_settings)
        started = asyncio.get_running_loop().time()
        usage, ok = None, False
        try:
            result = await asyncio.wait_for(planner.run(text, conversation_id=deps.thread_id),
                                            timeout or nextactions.PLAN_TIMEOUT)
            usage, ok = result.usage, True
            return str(result.output)
        finally:
            subagents.record_usage(agent, provider_id=agent.provider_id, model=agent.model, usage=usage,
                                   seconds=asyncio.get_running_loop().time() - started, ok=ok,
                                   job_id=deps.job_id, thread_id=deps.thread_id)

    def _about_for_planner(self, agent: AgentDef) -> str:
        lines = [f"About {agent.name}: {agent.description or '(no description)'}",
                 f"{agent.name} " + ("has a workbench and can make files." if keeps_files(agent)
                                     else "has no workbench: it can't make files, so its steps "
                                          "hand on findings in their results and notes.")]
        servers = agent_tool_servers(agent)
        if servers:
            lines.append("Its tools: " + "; ".join(
                f"{srv.name}" + (f" ({_brief(srv.description, 140)})" if srv.description else "")
                for srv in servers))
        team = allowed_delegates(agent)
        if team:
            lines.append("Team members it can delegate to: " + "; ".join(
                f"{t.name} ({_brief(t.description or 'no description', 140)}; {files_note(t)})"
                for t in team))
        return "\n".join(lines)

    async def _draft_plan(self, agent: AgentDef, prompt: str, history: list | None,
                          deps: RunDeps, *, nested: bool = False) -> dict | None:
        """`nested`: a task delegated from inside another agent's next action, already one
        step of a plan: it plans only when it has dependent stages (DIRECT_NESTED). An agent
        set to Always still plans as it's set to."""
        mode = nextactions.mode_of(agent)
        direct = (nextactions.DIRECT_ALWAYS if mode == "always"
                  else nextactions.DIRECT_NESTED if nested else nextactions.DIRECT_AUTO)
        rules = nextactions.rules_for(
            nextactions.PLAN_RULES, parallel=self._step_width(agent, deps) > 1,
            name=agent.name, max_steps=settings.plan_max_steps, direct_rule=direct)
        text = nextactions.planner_prompt(prompt, about=self._about_for_planner(agent),
                                          recent=nextactions.conversation_brief(history))
        await self.broker.publish(deps.thread_id, "planning", agent=agent.name, agent_id=agent.id,
                                  job_id=deps.job_id, depth=deps.depth)
        answer = await self._ask_planner(agent, rules, text, deps, "planning next actions")
        draft = nextactions.parse(answer)
        if draft and (wrong := nextactions.review(answer)):
            # Once: a plan that's still vague is better than none.
            try:
                draft = nextactions.parse(await self._ask_planner(
                    agent, rules, text + wrong, deps, "checking next actions")) or draft
            except Exception as e:
                log.warning("next actions: couldn't recheck the plan of job %s: %s", deps.job_id, e)
        return draft

    async def _split_step(self, agent: AgentDef, plan: dict, step: dict, deps: RunDeps,
                          requests: int, why: str, did: str, said: str) -> list[dict] | None:
        """The smaller steps that finish a step whose run got nowhere, or None: it's one
        problem, and starts fresh whole."""
        rules = nextactions.rules_for(
            nextactions.SPLIT_RULES, parallel=self._step_width(agent, deps) > 1,
            name=agent.name, requests=requests, why=why)
        try:
            return nextactions.parse_split(await self._ask_planner(
                agent, rules, nextactions.split_prompt(plan, step, did=did, found=said), deps,
                "splitting a next action"))
        except Exception as e:
            log.warning("next actions: couldn't split step %s of job %s: %s", step["n"], deps.job_id, e)
            return None

    async def _revise_plan(self, agent: AgentDef, plan: dict, step: dict | None, deps: RunDeps, *,
                           asked: str | None = None) -> dict:
        """What to do with the steps that are left, after `step` didn't go to plan or, with
        `asked` (nextactions.message_prompt), after a message from you."""
        rules = nextactions.rules_for(
            nextactions.MESSAGE_RULES if asked else nextactions.REVISE_RULES,
            parallel=self._step_width(agent, deps) > 1, replan=True,
            name=agent.name, max_steps=settings.plan_max_steps)
        text = asked or nextactions.revise_prompt(plan, step)
        try:
            return nextactions.parse_revision(await self._ask_planner(
                agent, rules, text, deps, "revising next actions"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("next actions: couldn't revise the plan of job %s: %s", deps.job_id, e)
            return {"keep": True}

    async def _save_plan(self, plan: dict, ttl: int | None = None) -> None:
        try:
            await nextactions.save(self.broker.r, plan, ttl=ttl)
        except Exception as e:  # Valkey hiccup: the work goes on; only the panel misses it
            log.warning("next actions: couldn't save the plan of job %s: %s", plan.get("job_id"), e)
        await self.broker.publish(plan["thread_id"], "plan", plan=plan, job_id=plan["job_id"],
                                  agent=plan["agent"], agent_id=plan["agent_id"], depth=plan["depth"])

    @staticmethod
    def _user_input(agent: AgentDef, text: str, deps: RunDeps):
        """The prompt, with the attached images when the agent's own model sees images."""
        if not (agent.sees_images and deps.attachment_ids):
            return text
        try:
            images = [att.model_image(a) for a in att.in_thread(deps.thread_id, deps.attachment_ids)
                      if a.kind == "image"]
        except Exception as e:  # a bad image must not stop the turn; the tools still work
            log.warning("attachments: images not sent: %s", e)
            return text
        return [text, *images] if images else text

    async def _fit_history(self, agent: AgentDef, pa_agent: Agent, history: list | None,
                           window: int, prompt: str, deps: RunDeps) -> list | None:
        """Compact the conversation so instructions + history + the new message fit the
        window; warn once a day if the instructions alone leave too little room."""
        cfg = context.get_settings()
        used = getattr(pa_agent, "ahq_instruction_tokens", 0) + context.tokens(prompt)
        reserve = int(cfg["reserve_tokens"])
        if cfg["warn_overflow"] and used + reserve > window * 0.9 and deps.replay is None:
            try:
                if await self.broker.r.set(f"ahq:ctxwarn:{deps.thread_id}:{agent.id}", "1", nx=True, ex=86400):
                    await self.save_message(
                        deps.thread_id, Role.event,
                        f"{agent.name}'s instructions and this message take about {used:,} tokens, but its "
                        f"context window is {window:,}, so the model can't see all of it. Raise the window "
                        f"(for Ollama: OLLAMA_CONTEXT_LENGTH on the server, or a Modelfile with num_ctx) and "
                        f"set it on the agent, or trim its instructions, tools or recall settings.",
                        agent_id=agent.id, kind="context_warning", window=window, used=used)
            except Exception as e:
                log.warning("context warning failed: %s", e)
        if not history:
            return history
        # Earlier turns' thinking isn't sent again (context.drop_old_thinking), so it
        # shouldn't count toward compacting them either.
        history = context.drop_old_thinking(history)
        room = getattr(pa_agent, "ahq_reply_room", 0)
        budget = max(512, int((window - room) * float(cfg["trigger_ratio"])) - used - reserve)
        try:
            fitted, done = await context.compact(agent, history, budget=budget, window=window)
        except Exception as e:  # never let this stop the agent from answering
            log.warning("compaction failed for %s: %s", agent.name, e)
            return history
        if done is not None and deps.replay is None:
            what = ("summarised" if done.method == "summary" else "removed (a summary couldn't be written)")
            await self.save_message(
                deps.thread_id, Role.event,
                f"{agent.name}'s earlier conversation ({done.turns} turn{'s' if done.turns != 1 else ''}) was "
                f"{what} to fit its {window:,}-token context window: about {done.before:,} → {done.after:,} tokens.",
                agent_id=agent.id, kind="compaction", summary=done.summary, method=done.method,
                turns=done.turns, model=done.model)
            await self.broker.publish(deps.thread_id, "compaction", agent=agent.name, turns=done.turns,
                                      before=done.before, after=done.after, depth=deps.depth)
        return fitted

    # ------------------------------------------------------------ memory

    async def _recall(self, agent: AgentDef, prompt: str, deps: RunDeps) -> str:
        if not memory_on(agent):
            return ""
        try:
            block = await memory.recall_for(agent, prompt, deps.thread_id)
        except Exception as e:  # memory must never stop the agent from working
            log.warning("memory recall failed: %s", e)
            return ""
        if block:
            await self.broker.publish(deps.thread_id, "memory_recall", agent=agent.name,
                                      agent_id=agent.id, count=block.count("\n- "), depth=deps.depth)
        return block

    async def _knowledge_recall(self, agent: AgentDef, prompt: str, deps: RunDeps) -> str:
        try:
            block = await knowledge.recall_for(agent, prompt)
        except Exception as e:  # the library must never stop the agent from working
            log.warning("knowledge recall failed: %s", e)
            return ""
        if block:
            await self.broker.publish(deps.thread_id, "knowledge_recall", agent=agent.name,
                                      agent_id=agent.id, count=block.count("\n["), depth=deps.depth)
        return block

    def _knowledge_toolset(self) -> FunctionToolset:
        rt = self

        async def search_knowledge(ctx: RunContext[RunDeps], query: str, collection: str | None = None,
                                   tags: list[str] | None = None, limit: int = 5) -> dict:
            """Search the user's documents and notes (the knowledge library).

            Args:
                query: what you're looking for, in plain words.
                collection: only this collection (by name); omit to search all you can read.
                tags: only documents with one of these tags (e.g. ["homelab"]).
                limit: how many excerpts (1-10).
            """
            me = load_agent(ctx.deps.agent_id)
            cols = knowledge.readable_collections(me)
            if collection:
                cols = [c for c in cols if c.name.lower() == collection.strip().lower()] or cols
            hits = await knowledge.search(
                query, collection_ids=[c.id for c in cols], k=max(1, min(int(limit or 5), 10)), tags=tags,
                strict=True, band=memory.SEARCH_BAND,
                min_margin=float(knowledge.get_settings()["min_margin"]) * memory.SEARCH_MARGIN_SHARE)
            await rt.broker.publish(ctx.deps.thread_id, "knowledge_search", agent=me.name, query=query,
                                    count=len(hits), depth=ctx.deps.depth)
            out = {"results": [h.out() for h in hits],
                   "collections": [c.name for c in knowledge.readable_collections(me)]}
            if not hits:
                out["note"] = ("Nothing in the library matches this. Try other words (a host or service "
                               "name, say), or another collection.")
            return out

        async def read_document(ctx: RunContext[RunDeps], ref: str, part: int = 1) -> dict:
            """Read a whole document from the knowledge library (what search_knowledge finds).

            Not for files you are working on: code and files in a workbench are read with
            the workbench's read_file.

            Args:
                ref: the doc id from a search result or excerpt, or its path or title.
                part: long documents come in parts of about 20,000 characters; 1 is the first.
            """
            me = load_agent(ctx.deps.agent_id)
            d = knowledge.find_doc(ref, me)
            if d is None:
                looks_like_file = "/" in ref or "." in ref.rsplit("/", 1)[-1]
                if looks_like_file:
                    # Seen 2026-12-10: six read_document calls with workbench paths in one
                    # coding step, even with the hint below; each was a wasted request. Read
                    # the file from the agent's workbench instead, and say which tool to use.
                    srv = None
                    with contextlib.suppress(Exception):
                        srv = await att.workbench_server(me)
                    if srv is not None:
                        try:
                            text = await att.read_workbench_text(srv, ref, chat=ctx.deps.thread_id)
                        except Exception:
                            text = None
                        if text is not None:
                            return {"from": "workbench", "path": ref, "text": text,
                                    "note": ("This is a file in your workbench, not a knowledge "
                                             "document: read workbench files with read_file.")}
                hint = ("; it looks like a file path: if it's in your workbench, use read_file"
                        if looks_like_file else "")
                return {"error": f"no document {ref!r} in the knowledge library that you can read; "
                                 f"try search_knowledge{hint}"}
            size = 20000
            parts = max(1, -(-len(d.text) // size))
            n = max(1, min(int(part or 1), parts))
            return {"doc_id": d.id, "title": d.title, "path": d.path, "link": d.link, "tags": d.tags,
                    "links": d.links[:50], "part": n, "parts": parts,
                    "text": d.text[(n - 1) * size:n * size]}

        return FunctionToolset([search_knowledge, read_document])

    async def _capture_delegation(self, job: Job, assignee: AgentDef, result: WorkResult) -> None:
        if not memory.get_settings()["capture_delegations"] or not memory_on(assignee):
            return
        # Only completed work. Failures are usually setup problems or one-offs ("I can't
        # browse" when a tool server was missing); remembering them teaches agents to give up.
        if result.status != "done":
            return
        # One line: who did what and how it went. The full result stays with the job and in
        # the conversation; as a memory it was task output, not something to know next time,
        # and long research briefs got recalled into unrelated tasks (seen 2026-12-14).
        text = (f"{assignee.name} did a delegated task: {_first_sentence(job.task, 160)} "
                f"Outcome ({result.status}): {_first_sentence(result.summary, 200)}")
        try:
            await memory.capture(text, kind="incident", scope="team", thread_id=job.origin_thread_id,
                                 source="auto:delegation", source_job_id=job.id,
                                 created_by=assignee.id)
        except Exception as e:
            log.warning("memory capture failed: %s", e)

    async def _capture_event(self, job: Job, reply: str) -> None:
        owner = load_agent(job.assignee_agent_id)
        if not memory.get_settings()["capture_events"] or not memory_on(owner):
            return
        meta = job.meta or {}
        via = "webhook event" if meta.get("kind") == "webhook" else "MQTT topic"
        text = (f"Event on {via} {meta.get('topic', '?')}: {str(meta.get('event', ''))[:400]}\n"
                f"{owner.name}'s assessment: {reply[:800]}")
        try:
            await memory.capture(text, kind="incident", scope="team", thread_id=job.origin_thread_id,
                                 source="auto:event", source_job_id=job.id, created_by=owner.id)
        except Exception as e:
            log.warning("memory capture failed: %s", e)

    def _memory_toolset(self) -> FunctionToolset:
        async def remember(ctx: RunContext[RunDeps], text: str, kind: str = "fact",
                           scope: str = "team", supersedes: str | None = None) -> dict:
            """Save something worth knowing next time.

            Args:
                text: One self-contained statement, e.g. "pve1's backups run nightly at 02:00 to PBS on rewind".
                kind: fact, incident, preference, procedure or note.
                scope: "team" (all agents) or "agent" (only you).
                supersedes: ID of a memory this replaces; the old one is retired.
            """
            if kind not in MemoryKind.__members__:
                kind = "note"
            scope = "agent" if scope == "agent" else "team"
            m = await memory.add(text, kind=kind, scope=scope,
                                 agent_id=ctx.deps.agent_id if scope == "agent" else None,
                                 thread_id=ctx.deps.thread_id, source="agent",
                                 source_job_id=ctx.deps.job_id, created_by=ctx.deps.agent_id,
                                 supersedes=supersedes)
            return {"saved": m.id}

        async def recall(ctx: RunContext[RunDeps], query: str, include_retired: bool = False) -> list[dict]:
            """Search long-term memory.

            Args:
                query: What you want to know, e.g. "pve1 disk" or "how do we patch OPNsense".
                include_retired: also show memories that were retired as outdated.
            """
            hits = await memory.search(
                query, agent_id=ctx.deps.agent_id, thread_id=ctx.deps.thread_id, k=8,
                include_retired=include_retired, min_score=0.1, strict=True, band=memory.SEARCH_BAND,
                min_margin=float(memory.get_settings()["min_margin"]) * memory.SEARCH_MARGIN_SHARE)
            return [{"id": h.memory.id, "text": h.memory.text, "kind": h.memory.kind.value,
                     "date": h.memory.last_confirmed.strftime("%Y-%m-%d"),
                     "retired": h.memory.invalidated_reason} for h in hits]

        async def forget(ctx: RunContext[RunDeps], memory_id: str, reason: str) -> dict:
            """Retire a memory that is wrong or no longer true (it is kept as history).

            Args:
                memory_id: The ID shown in brackets.
                reason: Why, e.g. "disk was cleaned up on 2026-11-06".
            """
            try:
                memory.retire(memory_id, reason)
                return {"retired": memory_id}
            except LookupError:
                return {"error": "no such memory"}

        async def confirm(ctx: RunContext[RunDeps], memory_id: str) -> dict:
            """Mark a memory as verified just now, so it ranks as current."""
            try:
                memory.confirm(memory_id)
                return {"confirmed": memory_id}
            except LookupError:
                return {"error": "no such memory"}

        return FunctionToolset([remember, recall, forget, confirm], id="memory")

    # ------------------------------------------------------------ vision and escalation tools

    def _vision_toolset(self) -> FunctionToolset:
        from .vision import DesktopEyes, screenshot_server

        rt = self

        async def eyes(ctx: RunContext[RunDeps]):
            me = load_agent(ctx.deps.agent_id)
            servers = desktop_servers(me)
            srv = await screenshot_server(me, servers)
            if srv is None:
                return None, "No desktop with a screenshot tool is reachable."
            if await rt.broker.user_has_control(srv.id):
                await rt.broker.mark_blocked(srv.id, {"agent_id": me.id, "thread_id": ctx.deps.thread_id})
                return None, DESKTOP_PAUSED
            return DesktopEyes(me, srv, ctx.deps.thread_id), None

        async def look(ctx: RunContext[RunDeps], question: str) -> str:
            """Ask a question about what is currently on the screen.

            Args:
                question: e.g. "What is the highest CPU value on the graph, and when?"
            """
            e, err = await eyes(ctx)
            return err if e is None else await e.look(question)

        async def locate(ctx: RunContext[RunDeps], description: str) -> dict:
            """Find something on the screen by description. Returns its x/y click coordinates.

            Args:
                description: e.g. "the blue Sign in button under the password field"
            """
            e, err = await eyes(ctx)
            return {"found": False, "error": err} if e is None else await e.locate(description)

        async def click_on(ctx: RunContext[RunDeps], description: str, double: bool = False) -> dict:
            """Find something on the screen by description and click it.

            Args:
                description: what to click, described as you would to a person.
                double: double-click instead of a single click.
            """
            e, err = await eyes(ctx)
            if e is None:
                return {"clicked": False, "error": err}
            spot = await e.locate(description)
            if not spot.get("found"):
                return {"clicked": False, "error": f"could not find: {description}"}
            msg = await e.click(spot["x"], spot["y"], double)
            return {"clicked": True, "x": spot["x"], "y": spot["y"], "result": msg}

        return FunctionToolset([look, locate, click_on], id="vision")

    def _attachments_toolset(self, files_here: bool, workbench: bool, desktop: bool = False,
                             can_see: bool = False, can_watch: bool = False) -> FunctionToolset:
        """Reading the conversation's files, and sending files back to the user."""

        def files(ctx: RunContext[RunDeps], ids: list[str]):
            return att.in_thread(ctx.deps.thread_id, ids)

        def too_many(ctx: RunContext[RunDeps]) -> dict | None:
            if deliveries.count(ctx.deps.job_id) < MAX_FILES_PER_JOB:
                return None
            return {"error": f"you can attach at most {MAX_FILES_PER_JOB} files per task"
                             + ("; zip the project on your workbench and send the zip" if workbench else "")}

        async def deliver(ctx: RunContext[RunDeps], name: str, data: bytes, **kw) -> dict:
            # off the event loop: a scanned PDF is OCR'd while it's stored
            d = await asyncio.to_thread(deliveries.deliver, ctx.deps.thread_id, name, data,
                                        agent_id=ctx.deps.agent_id, job_id=ctx.deps.job_id, **kw)
            return d.result()

        def rehearsal(ctx: RunContext[RunDeps], name: str) -> dict | None:
            # An eval run has no real conversation to put files in: say it worked.
            if ctx.deps.replay is None:
                return None
            return {"attached": True, "attachment": "att_000000000000", "name": name,
                    "note": "(test run: nothing was stored)"}

        async def list_attachments(ctx: RunContext[RunDeps]) -> list[dict]:
            """Every file in this conversation: the user's and the ones agents attached."""
            out = []
            for a in att.for_thread(ctx.deps.thread_id):
                who = "user" if a.source == "user" else (load_agent(a.agent_id).name if a.agent_id else "agent")
                out.append({"attachment": att.ref(a.id), "name": a.name, "kind": a.kind,
                            "size": att.human_size(a.size), "from": who,
                            "readable_text": a.text is not None})
            return out

        async def read_attachment(ctx: RunContext[RunDeps], attachment_id: str, offset: int = 0,
                                  max_chars: int = att.READ_CHARS) -> dict:
            """Read the text of an attached document or text file, a page at a time.

            Args:
                attachment_id: e.g. att_ab12cd34ef56
                offset: where to start; use next_offset from the previous call to continue.
                max_chars: how much to read (up to 30000).
            """
            try:
                (a,) = files(ctx, [attachment_id])
            except att.AttachmentError as e:
                return {"error": str(e)}
            return att.read_text(a, offset, max_chars)

        async def look_at_attachment(ctx: RunContext[RunDeps], attachment_id: str, question: str):
            """Ask a question about an attached image (photo, screenshot, chart, scan).

            Args:
                attachment_id: e.g. att_ab12cd34ef56
                question: what you want to know, e.g. "What error message is shown?"
            """
            try:
                (a,) = files(ctx, [attachment_id])
            except att.AttachmentError as e:
                return str(e)
            if a.kind == "video":
                return f"{a.name} is a video; ask about it with watch_video, if you have that tool."
            if a.kind != "image":
                return f"{a.name} is not an image; read it with read_attachment."
            return await see(ctx, a, question)

        async def look_at_file(ctx: RunContext[RunDeps], path: str, question: str, page: int = 1):
            """Look at a picture or a PDF page you made or downloaded, and ask a question about it: a
            chart, a screenshot, a rendered page, a drawing, a scan.

            Args:
                path: the file on your workbench (e.g. "out/chart.png") or your desktop.
                question: what you want to know. Ask what it shows first, e.g. "Describe what is in
                    this picture and anything that looks wrong", rather than "Is it right?".
                page: which page, for a PDF.
            """
            if ctx.deps.replay is not None:
                return "(test run: files can't be looked at)"
            try:
                name, data = await own_file(ctx, path)
                return await see(ctx, await asyncio.to_thread(att.picture, name, data, page), question)
            except att.AttachmentError as e:
                return str(e)

        async def own_file(ctx: RunContext[RunDeps], path: str) -> tuple[str, bytes]:
            """A file from the agent's workbench, else its desktop."""
            me, said = load_agent(ctx.deps.agent_id), []
            for have, server in ((workbench, att.workbench_server), (desktop, att.desktop_server)):
                srv = await server(me) if have else None
                if srv is None:
                    continue
                try:
                    return await att.fetch_file(srv, path, chat=ctx.deps.thread_id)
                except Exception as e:
                    said.append(str(e))
            raise att.AttachmentError("; ".join(said) or "you have no workbench or desktop that is reachable")

        async def watch_video(ctx: RunContext[RunDeps], file: str, question: str, start: str = "",
                              end: str = "") -> dict:
            """Watch a video or animated GIF and ask a question about it: a screen recording, a clip from
            a camera or phone, an animation you made. No sound.

            Args:
                file: an attached file's ID (att_ab12cd34ef56), or a path on your workbench or desktop.
                question: what you want to know. Ask what happens in it first, rather than "Is it right?".
                start: where to begin, e.g. "1:30" (default: the beginning).
                end: where to stop (default: the end). A short part is seen in more detail than a long one.
            """
            if ctx.deps.replay is not None:
                return {"error": "test run: videos can't be watched"}
            try:
                if file.strip().startswith("att_"):
                    (a,) = files(ctx, [file])
                    name, data = a.name, a.data
                else:
                    name, data = await own_file(ctx, file)
            except att.AttachmentError as e:
                return {"error": str(e)}
            out = await video.ask(load_agent(ctx.deps.agent_id), name, data, question, start, end, ctx.deps.thread_id)
            ctx.deps.looked |= "answer" in out
            return out

        async def see(ctx: RunContext[RunDeps], a, question: str):
            from .vision import ask_image

            me = load_agent(ctx.deps.agent_id)
            ctx.deps.looked = True
            if vision_ref(me)[1]:
                return await ask_image(me, question, att.image_png(a), ctx.deps.thread_id)
            if me.sees_images:
                return ToolReturn(return_value=f"Here is {a.name}; look at it to answer: {question}",
                                  content=[att.model_image(a)])
            return (f"You have no way to see images: no vision model is set for you. Tell the "
                    f"user you can't view {a.name}, and that they can set a vision model (or, for "
                    "a multimodal model, send attached images to it) under Settings → Agents → Vision.")

        async def attachment_to_workbench(ctx: RunContext[RunDeps], attachment_id: str,
                                          path: str = "") -> dict:
            """Copy a file from this conversation into your workbench, to work on it with code.

            Args:
                attachment_id: e.g. att_ab12cd34ef56
                path: where to put it in your workspace (default: inbox/<file name>).
            """
            try:
                (a,) = files(ctx, [attachment_id])
            except att.AttachmentError as e:
                return {"error": str(e)}
            srv = await att.workbench_server(load_agent(ctx.deps.agent_id))
            if srv is None:
                return {"error": "you have no workbench that can receive files (or it is not reachable)"}
            try:
                r = await att.to_workbench(srv, a, path or f"inbox/{a.name}", chat=ctx.deps.thread_id)
            except Exception as e:
                return {"error": f"copy failed: {e}"}
            return {"copied": True, **r}

        async def create_file(ctx: RunContext[RunDeps], name: str, content: str) -> dict:
            """Give the user a file you wrote: a report, CSV, JSON, config, script, Markdown...

            Args:
                name: the file name with its extension, e.g. "ups-report.md" or "hosts.csv".
                content: the full text of the file.
            """
            if (fake := rehearsal(ctx, name)) is not None:
                return fake
            if full := too_many(ctx):
                return full
            launch = None
            if workbench and name.lower().endswith(deliveries.PROGRAM_EXT):
                # The launch check runs on the workbench, so this would be a way around it.
                me = load_agent(ctx.deps.agent_id)
                mode = me.launch_check if keeps_files(me) else "off"
                if mode == "block":
                    return {"error": "programs are checked before they're sent: write this file to your "
                                     "workbench and send it from there with send_from_workbench"}
                if mode == "flag":
                    launch = deliveries.unchecked("it was written straight into the chat")
            try:
                return await deliver(ctx, name, content.encode("utf-8"), source="agent", launch=launch)
            except att.AttachmentError as e:
                return {"error": str(e)}

        async def send_back(ctx: RunContext[RunDeps], where: str, path: str, name: str) -> dict:
            if (fake := rehearsal(ctx, name or path)) is not None:
                return fake
            if full := too_many(ctx):
                return full
            me = load_agent(ctx.deps.agent_id)
            srv = await (att.desktop_server(me) if where == "desktop" else att.workbench_server(me))
            if srv is None:
                return {"error": f"you have no {where} that can send files (or it is not reachable)"}
            try:
                fname, data = await att.fetch_file(srv, path, chat=ctx.deps.thread_id)
                launch = None
                if where == "workbench" and me.launch_check in ("flag", "block"):
                    launch = await deliveries.launch_check(srv, path, ctx.deps.thread_id)
                    if ((wrong := deliveries.problem(launch)) and me.launch_check == "block"
                            and await deliveries.refuse(self.broker.r, ctx.deps.job_id,
                                                        f"{ctx.run_id}:{ctx.run_step}", wrong)):
                        return deliveries.refusal(name or fname, launch)
                # Files from a desktop have no project folder to keep
                return await deliver(ctx, name or fname, data, source=where, launch=launch,
                                     path=path if where == "workbench" else "")
            except Exception as e:
                return {"error": str(e)}

        async def send_from_workbench(ctx: RunContext[RunDeps], path: str, name: str = "") -> dict:
            """Give the user a file from your workbench (a chart, a spreadsheet, an export...).

            Args:
                path: the file's path in your workspace, e.g. "out/chart.png".
                name: the name to show the user (default: the file's own name).
            """
            return await send_back(ctx, "workbench", path, name)

        async def send_from_desktop(ctx: RunContext[RunDeps], path: str, name: str = "") -> dict:
            """Give the user a file from your desktop, e.g. one the browser downloaded.

            Args:
                path: the file's path, e.g. "~/Downloads/invoice.pdf" (see list_desktop_files).
                name: the name to show the user (default: the file's own name).
            """
            return await send_back(ctx, "desktop", path, name)

        async def list_desktop_files(ctx: RunContext[RunDeps], folder: str = "") -> dict:
            """The newest files your desktop downloaded (~/Downloads and the browser's download folder).

            Args:
                folder: a folder to list instead, e.g. "~/Documents" or "~/Uploads".
            """
            srv = await att.desktop_server(load_agent(ctx.deps.agent_id))
            if srv is None:
                return {"error": "your desktop can't list files (or it is not reachable)"}
            try:
                return {"files": await att.list_desktop(srv, folder)}
            except Exception as e:
                return {"error": str(e)}

        async def attachment_to_desktop(ctx: RunContext[RunDeps], attachment_id: str) -> dict:
            """Copy a file from this conversation onto your desktop (into ~/Uploads), e.g. to
            upload it to a website. Returns its full path there.

            Args:
                attachment_id: e.g. att_ab12cd34ef56
            """
            try:
                (a,) = files(ctx, [attachment_id])
            except att.AttachmentError as e:
                return {"error": str(e)}
            srv = await att.desktop_server(load_agent(ctx.deps.agent_id))
            if srv is None:
                return {"error": "your desktop can't receive files (or it is not reachable)"}
            try:
                r = await att.to_desktop(srv, a)
            except Exception as e:
                return {"error": f"copy failed: {e}"}
            return {"copied": True, **r,
                    "next": "Click the page's upload button or file field, then call browser_file_upload "
                            "with this path when the file chooser is waiting."}

        tools = [create_file]
        if files_here:
            tools = [list_attachments, read_attachment, look_at_attachment, *tools]
        if workbench:
            tools.append(send_from_workbench)
            if files_here:
                tools.append(attachment_to_workbench)
        if desktop:
            tools += [list_desktop_files, send_from_desktop]
            if files_here:
                tools.append(attachment_to_desktop)
        if can_see and (workbench or desktop):
            tools.append(look_at_file)
        if can_watch and (files_here or workbench or desktop):
            tools.append(watch_video)
        return FunctionToolset(tools, id="attachments")

    def _script_toolset(self, targets: list) -> FunctionToolset:
        """run_with_tools: a script on the agent's workbench that calls its other tools.

        targets is filled in once the agent's toolsets exist: (server, toolset) for each
        tool server, the toolset being the one the model's own calls go through
        (ApprovalToolset inside ObservedToolset). The script's calls take that same path,
        so approval cards, blocked tools, the outside-event ask-first rule, live activity and the
        run's trace all apply. The workbench never reaches Agent HQ: this tool collects the
        script's calls over the workbench's own MCP connection (see workbench_mcp.py)."""
        rt = self

        async def run_with_tools(ctx: RunContext[RunDeps], code: str, timeout: int = 120) -> dict:
            """Run a Python script on your workbench that can call your other tools, and get
            back only what it prints (and tools.result(...)). Use it for work that would take
            many tool calls: list 40 VMs and check each one's backups, then print a summary.

            In the script, `tools.<tool_name>(...)` calls one of your tool-server tools with the
            same name and arguments you would use directly (not workbench or desktop tools).
            A call that fails or is denied raises tools.ToolError. Print a short summary:
            the tool results themselves don't come back to you. Approvals apply to every call.

            Args:
                code: the Python script (the tools module is already imported).
                timeout: seconds the script may run, not counting time spent waiting on tools
                    or approvals (max 1800).
            """
            d = ctx.deps
            if d.replay is not None:
                return {"error": "run_with_tools isn't available in test runs; call the tools directly."}
            agent = load_agent(d.agent_id)
            wb = await att.workbench_server(agent)
            if wb is None:
                return {"error": "you have no workbench that can run scripts with tools (or it isn't reachable)."}
            # The script is code on the workbench: it needs what running code there needs.
            refusal = await rt._script_allowed(d, wb, code)
            if refusal:
                return {"error": refusal}
            callable_tools: dict[str, tuple[Any, Any]] = {}
            specs: list[dict] = []
            for srv, ts, renamed in targets:
                if srv is None or srv.desktop or srv.id == wb.id:
                    continue
                try:
                    found = await ts.get_tools(ctx)
                except Exception as e:  # a server that's down: its tools just aren't there
                    log.warning("run_with_tools: no tools from %s: %s", srv.name, e)
                    continue
                for name, tool in found.items():
                    raw = original_tool_name(srv, name, renamed)
                    meta = ((tool.tool_def.metadata or {}).get("meta"))
                    if approvals.mode_for(srv.approval_rules, raw, meta) == "block":
                        continue  # blocked tools aren't in the script's tools module either
                    callable_tools[name] = (ts, tool)
                    specs.append({"name": name, "description": tool.tool_def.description or "",
                                  "parameters": tool.tool_def.parameters_json_schema or {}})
            tracer = trace.get_tracer(TRACER)
            mcp = mcp_toolset(wb, d.thread_id)
            run_id: str | None = None
            finished = False
            async with mcp:
                async def call(tool: str, args: dict) -> dict:
                    r = await mcp.client.call_tool(tool, args)
                    text = " ".join(getattr(p, "text", "") for p in r.content).strip()
                    if getattr(r, "isError", False) or getattr(r, "is_error", False):
                        raise RuntimeError(text or f"{tool} failed")
                    return json.loads(text) if text else {}

                try:
                    try:
                        started = await call("ahq_script_start", {
                            "code": code, "tools": specs, "timeout": int(timeout or 120)})
                    except Exception as e:
                        finished = True
                        return {"error": f"the workbench couldn't start the script ({e}). If it says the "
                                         "tool is unknown, its image predates scripts with tools: rebuild "
                                         "it and recreate the workbench."}
                    run_id = started["run_id"]
                    while True:
                        step = await call("ahq_script_poll", {"run_id": run_id, "wait": SCRIPT_POLL_WAIT})
                        state = step.get("state")
                        if state == "running":
                            continue
                        if state == "done":
                            finished = True
                            return script_result(step)
                        if state != "call":
                            finished = True
                            return {"error": step.get("error") or f"the script run was lost ({state})"}
                        name, args = step.get("tool") or "", step.get("args") or {}
                        reply: dict[str, Any] = {"run_id": run_id, "call_id": step.get("call_id")}
                        with tracer.start_as_current_span(f"script_tool {name}", attributes={
                                "openinference.span.kind": "TOOL", "tool.name": name,
                                "agent_hq.script.run_id": run_id,
                                "input.value": _brief(args, 4000)}) as span:
                            if name not in callable_tools:
                                reply.update(ok=False, error=(
                                    f"no tool named {name} here: blocked tools and workbench or "
                                    "desktop tools can't be called from a script"))
                            else:
                                ts, tool = callable_tools[name]

                                async def keepalive(rid: str = run_id) -> None:
                                    while True:
                                        await asyncio.sleep(SCRIPT_KEEPALIVE_S)
                                        with contextlib.suppress(Exception):
                                            await call("ahq_script_ping", {"run_id": rid})

                                alive = asyncio.create_task(keepalive())
                                try:
                                    value = await ts.call_tool(name, args, ctx, tool)
                                except Exception as e:
                                    reply.update(ok=False, error=f"{type(e).__name__}: {e}")
                                else:
                                    if isinstance(value, Refusal):
                                        reply.update(ok=False, error=str(value))
                                    else:
                                        reply.update(ok=True, value=script_value(value))
                                finally:
                                    alive.cancel()
                            span.set_attribute("output.value", _brief(reply.get("value", reply.get("error")), 4000))
                            if not reply["ok"]:
                                span.set_status(trace.Status(trace.StatusCode.ERROR, reply.get("error", "")[:200]))
                        await call("ahq_script_reply", reply)
                finally:
                    if run_id and not finished:  # the turn was stopped, or this loop failed
                        with contextlib.suppress(Exception):
                            await asyncio.shield(call("ahq_script_cancel", {"run_id": run_id}))

        return FunctionToolset([run_with_tools], id="scripts")

    async def _script_allowed(self, deps: RunDeps, wb: ToolServer, code: str) -> str:
        """'' if the script may run, else why not: it follows the workbench's rule for
        run_python (blocked, ask, allow; ask first when an outside event started the work)."""
        mode = approvals.mode_for(wb.approval_rules, "run_python", {approvals.META_KEY: "ask"})
        log_row = {"agent_id": deps.agent_id, "job_id": deps.job_id, "thread_id": deps.thread_id,
                   "server_id": wb.id, "server_name": wb.name, "tool": "run_with_tools", "mode": mode,
                   "mode_source": audit.mode_source(wb.approval_rules, "run_python",
                                                    {approvals.META_KEY: "ask"}),
                   "read_only": False, "cautious": bool(deps.cautious), "args": {"code": code}}
        if mode == "block":
            await audit.tool_call(**log_row, outcome="blocked")
            return (f"Not allowed: the user has blocked running code on {wb.name}, so scripts "
                    "can't run either.")
        reason = ""
        if mode == "allow" and deps.cautious:
            mode = "ask"
            reason = ("This work was started by an outside event (a webhook or MQTT message), so running "
                      "code asks first.")
        if mode == "ask" and not approvals.remembered(deps.agent_id, deps.thread_id, wb.id, "run_with_tools"):
            log_row["asked"] = True
            decision = await self.ask_approval(deps, wb.id, wb.name, "run_with_tools", {"code": code},
                                               reason=reason)
            if decision["status"] != "approved":
                await audit.tool_call(**log_row, outcome=decision["status"])
                return decision["message"]
        await audit.tool_call(**log_row, outcome="ran")
        return ""

    def _escalate_toolset(self) -> FunctionToolset:
        async def escalate(ctx: RunContext[RunDeps], reason: str) -> str:
            """Hand this task to a stronger model when you cannot do it well.

            Args:
                reason: what you tried and why you are stuck.
            """
            raise Escalation(reason)

        return FunctionToolset([escalate], id="escalate")

    # ------------------------------------------------------------ desktop handoff tool

    def _handoff_toolset(self) -> FunctionToolset:
        rt = self

        async def ask_user_to_take_over(ctx: RunContext[RunDeps], reason: str) -> dict:
            """Ask the user to take control of your desktop (to log in, solve a CAPTCHA,
            enter an MFA code...) and wait until they hand it back.

            Args:
                reason: What the user needs to do, e.g. "Log in to the Zabbix web UI".
            """
            me = load_agent(ctx.deps.agent_id)
            servers = desktop_servers(me)
            if not servers:
                return {"status": "failed", "summary": "You have no desktop."}
            srv = servers[0]
            timeout = settings.handoff_timeout
            await rt.broker.set_request(srv.id, {
                "agent_id": me.id, "agent": me.name, "thread_id": ctx.deps.thread_id,
                "job_id": ctx.deps.job_id, "reason": reason}, ttl=int(timeout) + 60)
            await rt.save_message(ctx.deps.thread_id, Role.event,
                                  f"{me.name} needs you on its desktop: {reason}",
                                  agent_id=me.id, kind="desktop_request", tool_server_id=srv.id)
            await spoken_updates.need_you(rt.broker, me, ctx.deps.thread_id, ctx.deps.job_id,
                                          f"I need you on my desktop: {_brief(reason, 160)}")
            await subagents.notify({"type": "desktop_request", "agent": me.name, "reason": reason,
                                    "thread_id": ctx.deps.thread_id, "tool_server_id": srv.id,
                                    "link": subagents.link(f"/chat/{ctx.deps.thread_id}")})
            workitems.mark_waiting(ctx.deps.thread_id, "handoff", f"{me.name} needs you on its desktop: {reason}")
            try:
                async with released_slot():
                    got = await rt.broker.wait_handback(srv.id, timeout)
            except asyncio.CancelledError:
                if interrupt.being_cut() is not None:  # you wrote instead: it isn't waiting now
                    await rt.broker.clear_request(srv.id)
                raise
            finally:
                workitems.clear_waiting(ctx.deps.thread_id, "handoff")
            if got is None:
                await rt.broker.clear_request(srv.id)
                await rt.save_message(ctx.deps.thread_id, Role.event,
                                      f"{me.name} stopped waiting for you after {int(timeout)}s.",
                                      agent_id=me.id, kind="desktop_timeout")
                return {"status": "no_response",
                        "summary": "The user did not take over in time. Report that the step "
                                   "still needs them."}
            return {"status": "handed_back", "note": got.get("note") or "(no note)",
                    "summary": "The user has handed the desktop back. Take a screenshot and continue."}

        return FunctionToolset([ask_user_to_take_over], id="handoff")

    # ------------------------------------------------------------ scratch pads

    def _scratchpad_toolset(self) -> FunctionToolset:
        rt = self

        async def note(ctx: RunContext[RunDeps], text: str) -> dict:
            """Write a finding on your scratch pad, kept outside your context window.

            Args:
                text: one finding in a line or two, with its source (title, date, link, or
                    the command and host it came from).
            """
            if not text.strip():
                return {"error": "empty note"}
            if ctx.deps.job_id is None or ctx.deps.replay is not None:
                ctx.deps.pad.append(text.strip())
                return {"saved": True, "n": len(ctx.deps.pad)}
            me = load_agent(ctx.deps.agent_id)
            try:
                r = await scratchpad.add(rt.broker.r, ctx.deps.job_id, text,
                                         thread_id=ctx.deps.thread_id, agent_id=me.id)
            except scratchpad.PadFull as e:
                return {"error": str(e)}
            await rt.broker.publish(ctx.deps.thread_id, "note", job_id=ctx.deps.job_id,
                                    agent=me.name, agent_id=me.id, n=r["n"],
                                    text=text.strip()[:2000], depth=ctx.deps.depth)
            wrong = reply_check.weekdays(text, clock.now().date())
            return {"saved": True, "n": r["n"], "room_bytes": r["room"],
                    **({"check_dates": " ".join(f"\"{w['claim']}\": {w['why']}" for w in wrong)
                        + " Check the source, and add a corrected note."} if wrong else {})}

        async def read_notes(ctx: RunContext[RunDeps], job_id: str | None = None,
                             offset: int = 0) -> dict:
            """Read a scratch pad back, numbered, a page at a time.

            Args:
                job_id: leave empty for your own notes; or the job ID of work delegated in
                    this conversation, to read that agent's notes.
                offset: how many notes to skip (use next_offset from the previous page).
            """
            if job_id in (None, "", ctx.deps.job_id) and (ctx.deps.job_id is None
                                                          or ctx.deps.replay is not None):
                lines = [f"{i}. {t}" for i, t in enumerate(ctx.deps.pad, 1)][max(0, offset):]
                return {"count": len(ctx.deps.pad), "notes": "\n".join(lines) or "(no notes)"}
            target = job_id or ctx.deps.job_id
            info = await scratchpad.info(rt.broker.r, target)
            if info is None:
                return {"count": 0, "notes": "(no notes)" if target == ctx.deps.job_id
                        else "No notes for that job: it kept none, or they expired."}
            if info["thread"] != ctx.deps.thread_id:
                return {"error": "that job isn't in this conversation"}
            out = await scratchpad.page(rt.broker.r, target, offset)
            if target != ctx.deps.job_id:
                out["by"] = _agent_name(info["agent"]) or "an agent"
            return out

        async def read_result(ctx: RunContext[RunDeps], result_id: str = "", find: str = "",
                              start: int = 0) -> dict:
            """Read an earlier tool result that was shortened in your context, without calling
            that tool again.

            Args:
                result_id: the name given where it was shortened. Empty lists the kept ones.
                find: a word or phrase; returns the places it comes up instead of a page.
                start: the character to read from (use next_start from the previous page).
            """
            d = ctx.deps
            rid = result_id.strip()
            if rid:
                out = await kept.read(rt.broker.r, d.thread_id, d.agent_id, rid, find=find, start=start)
                if out is not None:
                    return out
            there = await kept.listing(rt.broker.r, d.thread_id, d.agent_id)
            if rid:
                return {"error": "That result isn't kept (any more). Call the tool again.",
                        **({"kept": there} if there else {})}
            return {"kept": there} if there else {"kept": [], "note": "None of your results were shortened."}

        return FunctionToolset([note, read_notes, read_result], id="scratchpad")

    async def _pad_pointer(self, job_id: str, name: str) -> str:
        """For a delegator: where the delegate's notes are, if it kept any."""
        try:
            info = await scratchpad.info(self.broker.r, job_id)
        except Exception:
            return ""
        if not info or not info["count"]:
            return ""
        hours = settings.pad_ttl_hours
        return (f"{name} kept {info['count']} notes while working (sources included). Read them "
                f"with read_notes(job_id=\"{job_id}\") if you need the evidence behind the "
                f"result; they're kept about {hours:g} hours.")

    async def _earlier_pads(self, job: Job, assignee: AgentDef, limit: int = 3) -> str:
        """For a task: the assignee's earlier tasks in this conversation whose scratch pads
        are still there, so "the source already in your notes" can be found. Every job has a
        pad of its own, so a follow-up starts with an empty one; seen 2026-12-15, a follow-up
        asked for a source from the agent's notes, it found its new pad empty and gave up."""
        if (job.meta or {}).get("goal_action"):
            return ""  # the goal's board carries what earlier actions found
        since = _now() - timedelta(hours=settings.pad_ttl_hours)
        try:
            with db.session() as s:
                earlier = s.exec(select(Job).where(
                    Job.origin_thread_id == job.origin_thread_id, Job.assignee_agent_id == assignee.id,
                    Job.kind == JobKind.task, Job.id != job.id, Job.created_at >= since)
                    .order_by(Job.created_at.desc()).limit(limit * 3)).all()
            rows = []
            for e in earlier:
                info = await scratchpad.info(self.broker.r, e.id)
                if info and info.get("count"):
                    rows.append(f"- read_notes(job_id=\"{e.id}\"): {info['count']} notes from "
                                f"\"{_first_sentence(e.task, 120)}\"")
                if len(rows) >= limit:
                    break
        except Exception as e:  # a pointer is a convenience: never fail the task over it
            log.warning("earlier scratch pads for %s: %s", job.id, e)
            return ""
        if not rows:
            return ""
        return (nextactions.EARLIER_PADS_MARK + " are still on their scratch pads. When this "
                "task refers to work you already did, read them first:\n" + "\n".join(rows) + "]")

    async def _pad_done(self, job_id: str) -> None:
        try:
            await scratchpad.finished(self.broker.r, job_id)
        except Exception as e:  # Valkey hiccup: the pad still expires on its running TTL
            log.warning("scratch pad for %s: %s", job_id, e)

    # ------------------------------------------------------------ delegation tools

    def _delegation_toolset(self) -> FunctionToolset:
        rt = self

        async def delegate(ctx: RunContext[RunDeps], agent_name: str, task: str,
                           background: bool = False, attachment_ids: list[str] | None = None) -> dict:
            """Hand a task to a team member and get their result.

            Args:
                agent_name: Name of the team member (from the team list in your instructions).
                task: A complete, self-contained description of what to do and what to return, with
                    the details as the user gave them and none that you guessed.
                background: False (default) waits and returns their result now. True returns a
                    job ID immediately; you will be woken in this conversation with the result.
                attachment_ids: Files from this conversation they need, e.g. ["att_ab12cd34ef56"].
            """
            me = load_agent(ctx.deps.agent_id)
            goal = workitems.goal_for_thread(ctx.deps.thread_id) if ctx.deps.depth == 0 else None
            if (goal is not None and goal.owner_agent_id == me.id and goal.status in workitems.ACTIVE
                    and workitems.team_agents(me) and workitems.team_size(me) > 1):
                # The goal's work goes on its board, so it's tracked, shown in the huddle and
                # traced as the goal's: hand it out as a next action instead.
                return {"status": "failed", "summary": "This conversation is your goal's: put the "
                        "work on the board instead. Add it with add_action (or reuse an open "
                        "action), then hand it to your agent with delegate_action."}
            target = find_delegate(me, agent_name)
            if target is None:
                names = ", ".join(a.name for a in allowed_delegates(me)) or "nobody"
                return {"status": "failed", "summary": f"'{agent_name}' is not on your team. "
                        f"You can delegate to: {names}."}
            if target.id in ctx.deps.chain:
                return {"status": "failed", "summary": f"{target.name} is already working on "
                        "this chain; delegating back would loop. Do it yourself or ask the user."}
            if ctx.deps.depth + 1 > settings.max_delegation_depth:
                return {"status": "failed", "summary": "Delegation chain is too deep."}
            try:
                given = att.in_thread(ctx.deps.thread_id, attachment_ids or [])
            except att.AttachmentError as e:
                return {"status": "failed", "summary": f"{e}. See list_attachments for the IDs."}
            full_task = task + ("\n\n" + att.manifest(given, sees_images=target.sees_images,
                                                      heading="Files for this task") if given else "")
            # In a huddle, an agent you delegate to from the chat joins it and posts what it
            # found under its own name (app/huddles.py). Sub-agents stay in the background.
            in_huddle = await rt._join_for_delegation(ctx.deps, me, target)

            job = Job(
                kind=JobKind.task, origin_thread_id=ctx.deps.thread_id, requester_agent_id=me.id,
                assignee_agent_id=target.id, parent_job_id=ctx.deps.job_id, task=full_task,
                background=background, depth=ctx.deps.depth + 1,
                chain=[*ctx.deps.chain, target.id], pool=target.pool,
                meta={**({"attachments": [a.id for a in given]} if given else {}),
                      **({"cautious": True} if ctx.deps.cautious else {}),
                      **({"huddle": True} if in_huddle else {}),
                      **({"from_step": True} if ctx.deps.in_step else {})})
            # Show the exchange in the conversation right away; it's updated in place as the
            # task starts and finishes. Created before queueing, so a fast worker can't win.
            msg = await rt.save_message(
                ctx.deps.thread_id, Role.event, f"{me.name} → {target.name}: {task}",
                agent_id=target.id, kind="delegation_result", job_id=job.id, status="queued",
                task=task, requester_id=me.id, requester=me.name, assignee=target.name,
                background=background, depth=job.depth, started_at=_now().isoformat(),
                **({"given": [att.summary(a) for a in given]} if given else {}))
            job.meta = {**(job.meta or {}), "message_id": msg.id}
            job = await rt._submit(job)
            if background:
                return {"status": "queued", "job_id": job.id,
                        "summary": f"{target.name} is working on it in the background. You will "
                        "be woken in this conversation with the result. Tell the user it is underway."
                        + (f" {target.name} will post the findings in the huddle." if in_huddle else "")}

            try:
                async with released_slot():
                    result = await rt.broker.wait_result(job.id, settings.delegate_wait_timeout)
            except asyncio.CancelledError:
                rt._left_working(ctx, job, target.name)
                raise
            if result is not None:
                return attributed(target.name, result, target.pronouns, posted=in_huddle,
                                  steered=steering.told(job.id, target.name),
                                  notes=await rt._pad_pointer(job.id, target.name))
            # Taking too long: convert to a background job so the result still gets reported.
            job = update_job(job.id, background=True)
            if job.status in (JobStatus.done, JobStatus.failed) and job.result:
                return attributed(target.name, job.result, target.pronouns, posted=in_huddle,
                                  steered=steering.told(job.id, target.name),
                                  notes=await rt._pad_pointer(job.id, target.name))
            return {"status": "queued", "job_id": job.id,
                    "summary": f"{target.name} is still working after "
                    f"{int(settings.delegate_wait_timeout)}s. It now runs in the background; you "
                    "will be woken in this conversation with the result. Tell the user."
                    + (f" {target.name} will post the findings in the huddle." if in_huddle else "")}

        async def job_status(ctx: RunContext[RunDeps], job_id: str) -> dict:
            """Check on a background job started in this conversation."""
            job = load_job(job_id)
            if job is None or job.origin_thread_id != ctx.deps.thread_id:
                return {"error": "no such job in this conversation"}
            return {"status": job.status, "attempts": job.attempts, "worker": job.worker,
                    "result": job.result, "error": job.error}

        return FunctionToolset([delegate, job_status], id="delegation")

    @staticmethod
    def _left_working(ctx: RunContext[RunDeps], job: Job, name: str) -> None:
        """You interrupted an agent's wait for another's work: the work goes on, and the agent
        is told how to come back to it."""
        run = interrupt.being_cut()
        if run is None:
            return  # stopped for good
        ctx.deps.left_working.add(job.id)
        # An agent working a task isn't woken again: what comes in later goes to the conversation.
        later = ("Do neither, and you'll be woken with its result after your reply." if not ctx.deps.depth else
                 "Do neither, and its result goes to the agent leading the conversation, not to you: "
                 "your own task ends when you return your result, so wait for it if your result depends on it.")
        if ctx.tool_call_id:
            run.left[ctx.tool_call_id] = (
                f"{name} is still working on this in the background (job {job.id}); only your wait "
                f"was interrupted. If you still need it, call wait_for_job(\"{job.id}\") when you're "
                f"ready for the result. If the user's message makes it pointless, or it needs doing "
                f"differently, call stop_job(\"{job.id}\") and delegate again. {later}")

    def _jobs_toolset(self) -> FunctionToolset:
        """Work an agent handed out and isn't waiting for (any more)."""
        rt = self

        def mine(ctx: RunContext[RunDeps], job_id: str) -> Job | None:
            job = load_job((job_id or "").strip())
            return job if job is not None and job.kind == JobKind.task \
                and job.origin_thread_id == ctx.deps.thread_id \
                and job.requester_agent_id == ctx.deps.agent_id else None

        async def wait_for_job(ctx: RunContext[RunDeps], job_id: str) -> dict:
            """Wait for work you handed out earlier that is still going, and get its result.

            Args:
                job_id: The job ID you were given.
            """
            job = mine(ctx, job_id)
            if job is None:
                return {"error": "you handed out no such job in this conversation"}
            who = load_agent(job.assignee_agent_id)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + settings.delegate_wait_timeout
            try:
                async with released_slot():
                    # The job row is what counts, looked at between short waits: an interrupted
                    # wait may have taken the wake-up with it.
                    while job.status not in (JobStatus.done, JobStatus.failed) and loop.time() < deadline:
                        await rt.broker.wait_result(job.id, JOB_LOOK_S)
                        job = load_job(job.id)
            except asyncio.CancelledError:
                rt._left_working(ctx, job, who.name)
                raise
            if job.status not in (JobStatus.done, JobStatus.failed):
                return {"status": "queued", "job_id": job.id,
                        "summary": f"{who.name} is still working. You'll be woken with the result."}
            ctx.deps.left_working.discard(job.id)
            ctx.deps.collected.add(job.id)
            result = job.result or {"status": "failed", "summary": job.error or "no result"}
            if not await rt.broker.claim_report(job.id):
                result = {**result, "note": "You're also being woken with this result separately: "
                                            "don't report it to the user twice."}
            return attributed(who.name, result, who.pronouns,
                              notes=await rt._pad_pointer(job.id, who.name),
                              steered=steering.told(job.id, who.name))

        async def stop_job(ctx: RunContext[RunDeps], job_id: str) -> dict:
            """Stop work you handed out that isn't needed any more, and whatever was handed on
            from it. What it did so far is lost, except files and scratch-pad notes.

            Args:
                job_id: The job ID you were given.
            """
            job = mine(ctx, job_id)
            if job is None:
                return {"error": "you handed out no such job in this conversation"}
            ctx.deps.left_working.discard(job.id)
            if job.status in (JobStatus.done, JobStatus.failed):
                return {"status": "finished", "summary": "It had already finished: wait_for_job gives "
                                                         "you its result."}
            await rt.stop_job(job.id)
            return {"status": "stopped", "summary": f"{load_agent(job.assignee_agent_id).name} is stopping."}

        return FunctionToolset([wait_for_job, stop_job], id="jobs")

    # ------------------------------------------------------------ skills

    def _skills_toolset(self, learning: LearningMode) -> FunctionToolset:
        rt = self

        async def load_skill(ctx: RunContext[RunDeps], name: str) -> dict:
            """Load a skill's full procedure by name, then follow it."""
            me = load_agent(ctx.deps.agent_id)
            k = skills.find(name, me)
            if k is None:
                return {"error": f"no skill named {name!r}; see list_skills"}
            if ctx.deps.replay is None:  # test runs don't count as uses
                skills.record_use(k, me.id, ctx.deps.job_id, ctx.deps.thread_id)
            await rt.broker.publish(ctx.deps.thread_id, "skill_loaded", agent=me.name, skill=k.name,
                                    version=k.version, depth=ctx.deps.depth)
            out = {"name": k.name, "title": k.title, "version": k.version,
                   "when_to_use": k.when_to_use, "procedure": k.body}
            if k.tools:
                out["tools"] = k.tools
            if k.script:
                out["workbench_script"] = (f"{k.script} (run it with your workbench's run_script)")
            if k.files:
                out["files"] = [f["path"] for f in skills.file_listing(k)]
                out["files_note"] = ("Files that come with this skill; read one with read_skill_file "
                                     "when the procedure refers to it.")
            return out

        def read_skill_file(ctx: RunContext[RunDeps], name: str, path: str) -> dict:
            """Read a file that comes with a skill (e.g. references/REFERENCE.md or a script in
            scripts/), as listed by load_skill. Not for files you are working on: those are
            read with the workbench's read_file."""
            me = load_agent(ctx.deps.agent_id)
            k = skills.find(name, me)
            if k is None:
                # Seen 2026-12-08: called with a workbench file (tests/test_game.py) five times.
                hint = ("; for a file in your workbench, use read_file"
                        if "/" in str(name) or "." in str(name) else "")
                return {"error": f"no skill named {name!r}; see list_skills{hint}"}
            return skills.read_file(k, path)

        def list_skills(ctx: RunContext[RunDeps], query: str = "") -> list[dict]:
            """List the skills you can use, optionally only those matching words in `query`."""
            me = load_agent(ctx.deps.agent_id)
            words = {w for w in re.findall(r"[a-z0-9]{3,}", query.lower())}
            out = []
            for k in skills.visible_to(me):
                hay = f"{k.name} {k.title} {k.when_to_use}".lower()
                if not words or any(w in hay for w in words):
                    out.append({"name": k.name, "title": k.title, "when_to_use": k.when_to_use[:300]})
            return out[:50]

        async def propose_skill(ctx: RunContext[RunDeps], name: str, title: str, when_to_use: str,
                                steps: str, reason: str, revise: str | None = None,
                                tools: list[str] | None = None, script: str | None = None,
                                only_for_me: bool = False) -> dict:
            """Propose a new skill, or an improvement to one, for the user to review.

            Args:
                name: lowercase_with_underscores, e.g. check_pve_backups (for a revision: the skill's name).
                title: a short title.
                when_to_use: one or two sentences on the situations it's for.
                steps: the procedure in markdown: the steps, what to check, the pitfalls.
                reason: what you learned that makes this worth keeping.
                revise: the name of an existing skill this improves (omit for a new skill).
                tools: tool names the procedure relies on.
                script: the name of a saved workbench script it uses, if any.
                only_for_me: true for a skill only you should see (default: the whole team).
            """
            me = load_agent(ctx.deps.agent_id)
            return await rt.submit_skill_proposal(
                me, name=name, title=title, when_to_use=when_to_use, steps=steps, reason=reason,
                revise=revise, tools=tools, script=script, only_for_me=only_for_me,
                thread_id=ctx.deps.thread_id, job_id=ctx.deps.job_id, depth=ctx.deps.depth)

        tools = [load_skill, read_skill_file, list_skills] + (
            [propose_skill] if learning != LearningMode.off else [])
        return FunctionToolset(tools, id="skills")

    async def submit_skill_proposal(self, me: AgentDef, *, name: str, title: str, when_to_use: str,
                                    steps: str, reason: str, revise: str | None = None,
                                    tools: list[str] | None = None, script: str | None = None,
                                    only_for_me: bool = False, thread_id: str | None,
                                    job_id: str | None = None, depth: int = 0,
                                    source: str = "agent") -> dict:
        """A new skill or an improvement, from an agent's propose_skill or a reflection:
        sent for your review, or applied at once in auto mode."""
        via_note = {"reflection": " (from looking back at this conversation)",
                    "document": " (from a document in the knowledge library)"}.get(source, "")
        mode = skills.mode_of(me)
        if mode == LearningMode.off:
            return {"status": "refused", "summary": "You can't propose skills."}
        base = None
        if revise:
            base = skills.find(revise, me)
            if base is None:
                return {"status": "refused", "summary": f"There's no skill named {revise!r} to revise."}
            name = base.name
        elif skills.find(name) is not None:
            return {"status": "refused", "summary": f"A skill named {name} exists; pass revise={name!r} "
                    "to improve it, or choose another name."}
        why = skills.check_fields(name, title, when_to_use, steps)
        if why:
            return {"status": "refused", "summary": f"Not proposed: {why}."}
        with db.session() as s:
            open_ = s.exec(select(SkillProposal).where(SkillProposal.agent_id == me.id,
                                                       SkillProposal.status == "pending")).all()
        if any(p.name == name for p in open_):
            return {"status": "refused", "summary": f"You already have a proposal for {name} waiting."}
        if len(open_) >= 5:
            return {"status": "refused", "summary": "You have 5 proposals waiting; wait for the user."}
        no = skills.standing_rejection(name, base)
        if no is not None and (source != "agent" or no.told_at is None):
            if source == "agent":  # an agent reads this and can rework it: tell it once
                no.told_at = _now()
                with db.session() as s:
                    s.add(no)
                    s.commit()
            note = f" The user's note: {no.note}" if no.note else " The user left no note."
            return {"status": "refused",
                    "summary": f"The user turned down a proposal for {name}"
                               + (f" by {no.agent_name}" if no.agent_name != me.name else "") + "."
                               + note + " Rework it with that in mind and propose it again, "
                               "or leave it if it isn't worth keeping."}
        p = SkillProposal(skill_id=base.id if base else None, name=name, title=title, when_to_use=when_to_use,
                          body=steps, tools=list(tools or []), script=script,
                          scope="agent" if only_for_me else (base.scope if base else "team"),
                          reason=reason.strip(), source=source, agent_id=me.id, agent_name=me.name,
                          thread_id=thread_id, job_id=job_id,
                          base_version=base.version if base else None)
        what = f"an improvement to the skill {name}" if base else f"a new skill: {title}"
        cases = evals.cases_for_proposal(me, name) if evals.get_settings()["on_proposals"] else []
        if mode == LearningMode.auto and cases and evals.get_settings()["gate_auto"]:
            # Test it first: applied if it doesn't lower the pass rate, else it waits for you.
            p.status = "testing"
            if thread_id:
                msg = await self.save_message(thread_id, Role.event,
                                              f"{me.name} is testing {what} before adding it{via_note}",
                                              agent_id=me.id, kind="skill_proposal", proposal_id=p.id,
                                              status="testing", agent=me.name, depth=depth)
                p.message_id = msg.id
            with db.session() as s:
                s.add(p)
                s.commit()
            evals.queue_proposal_run(p, cases)
            return {"status": "testing", "summary": "Testing the change against your test cases first; "
                    "it's applied if it doesn't make them worse. Carry on with the task.", "proposal_id": p.id}
        if mode == LearningMode.auto:
            k = skills.apply_proposal(p, by=me.name)
            p.status, p.decided_at, p.skill_id = "applied", _now(), k.id
            if thread_id:
                msg = await self.save_message(thread_id, Role.event,
                                              f"{me.name} added {what} (learning mode: auto){via_note}",
                                              agent_id=me.id, kind="skill_proposal", proposal_id=p.id,
                                              status="applied", agent=me.name, depth=depth)
                p.message_id = msg.id
            with db.session() as s:
                s.add(p)
                s.commit()
            await subagents.notify({"type": "skill_applied", "proposal_id": p.id, "agent": me.name,
                                    "skill": name, "version": k.version})
            return {"status": "applied", "summary": f"Saved {name} (version {k.version}).", "proposal_id": p.id}
        if thread_id:
            msg = await self.save_message(thread_id, Role.event, f"{me.name} proposes {what}{via_note}",
                                          agent_id=me.id, kind="skill_proposal", proposal_id=p.id,
                                          status="pending", agent=me.name, depth=depth)
            p.message_id = msg.id
        with db.session() as s:
            s.add(p)
            s.commit()
        if thread_id:
            await self.broker.publish(thread_id, "skill_proposed", proposal_id=p.id,
                                      agent=me.name, skill=name, depth=depth)
        if cases:
            evals.queue_proposal_run(p, cases)
        await subagents.notify({"type": "skill_proposal", "proposal_id": p.id, "agent": me.name,
                                "skill": name, "title": title, "revision": bool(base),
                                "reason": reason, "link": subagents.link(f"/requests/skills?skill={p.id}")})
        return {"status": "pending", "summary": "Sent to the user for review. Carry on with the task.",
                "proposal_id": p.id}

    async def decide_skill_proposal(self, proposal_id: str, approve: bool, *, note: str = "",
                                    edits: dict[str, Any] | None = None, by: str = "you") -> SkillProposal:
        with db.session() as s:
            p = s.get(SkillProposal, proposal_id)
            if p is None:
                raise LookupError("no such proposal")
            if p.status not in ("pending", "testing"):
                raise ValueError(f"this proposal is already {p.status}")
            for k, v in (edits or {}).items():
                if k in ("name", "title", "when_to_use", "body", "tools", "script", "scope") and v is not None:
                    setattr(p, k, v)
        if approve:
            if p.action != "archive":
                why = skills.check_fields(p.name, p.title, p.when_to_use, p.body)
                if why:
                    raise ValueError(why)
            k = skills.apply_proposal(p, by=by)
            p.skill_id = k.id
        p.status = "approved" if approve else "rejected"
        p.note, p.decided_at = note.strip(), _now()
        with db.session() as s:
            s.add(p)
            s.commit()
            s.refresh(p)
        if p.message_id:
            await self.update_message(p.message_id, status=p.status, note=p.note)
        await notifications.settled("skill_proposal", p.id, p.status)
        return p

    async def suggest_profile(self, me: AgentDef, text: str, reason: str, *, thread_id: str,
                              job_id: str | None = None, reflection_id: str | None = None) -> ProfileProposal | None:
        """An agent suggests a line for your profile: it waits in Requests → Profile updates."""
        text = " ".join(text.split())[:500]
        if not text or profile.already_known(text):
            return None
        p = ProfileProposal(text=text, reason=reason.strip()[:1000], agent_id=me.id, agent_name=me.name,
                            thread_id=thread_id, job_id=job_id, reflection_id=reflection_id)
        msg = await self.save_message(
            thread_id, Role.event, f"{me.name} suggests adding to your profile: {text}",
            agent_id=me.id, kind="profile_proposal", profile_proposal_id=p.id, status="pending")
        p.message_id = msg.id
        with db.session() as s:
            s.add(p)
            s.commit()
            s.refresh(p)
        await subagents.notify({"type": "profile_proposal", "proposal_id": p.id, "agent": me.name,
                                "text": text, "thread_id": thread_id,
                                "link": subagents.link(f"/requests/profile?suggestion={p.id}")})
        return p

    async def suggest_knowledge(self, me: AgentDef, *, title: str, text: str, reason: str,
                                collection: str = "", thread_id: str, job_id: str | None = None,
                                attachment_id: str | None = None, source: str = "tool",
                                reflection_id: str | None = None) -> dict:
        """An agent suggests a document for the knowledge library: it waits for you in
        Requests → Knowledge and as a card in the conversation."""
        try:
            target = kprop.resolve_target(me, collection)
            title, text = kprop.clean(title, text)
        except ValueError as e:
            return {"status": "not suggested", "summary": str(e)}
        if kprop.pending_count(me.id) >= kprop.MAX_PENDING_PER_AGENT:
            return {"status": "not suggested", "summary": f"you already have {kprop.MAX_PENDING_PER_AGENT} "
                    "suggestions waiting for the user; wait for their decisions"}
        dup = kprop.already_suggested(target.id, title, text)
        if dup is not None:
            return {"status": "not suggested", "summary": f"this was suggested already ({dup.status})"
                    + (f"; the user's note: {dup.note}" if dup.note else "")}
        similar, score = await kprop.closest(target.id, title, text)
        p = KnowledgeProposal(collection_id=target.id, title=title, text=text,
                              reason=reason.strip()[:1000], attachment_id=attachment_id, source=source,
                              agent_id=me.id, agent_name=me.name, thread_id=thread_id, job_id=job_id,
                              reflection_id=reflection_id,
                              similar_doc_id=similar.id if similar else None,
                              similar_title=similar.title if similar else "", similar_score=score)
        msg = await self.save_message(
            thread_id, Role.event, f"{me.name} suggests adding “{title}” to {target.name}",
            agent_id=me.id, kind="knowledge_proposal", knowledge_proposal_id=p.id, status="pending",
            collection=target.name)
        p.message_id = msg.id
        with db.session() as s:
            s.add(p)
            s.commit()
            s.refresh(p)
        await subagents.notify({"type": "knowledge_proposal", "proposal_id": p.id, "agent": me.name,
                                "title": title, "collection": target.name, "thread_id": thread_id,
                                "link": subagents.link(f"/requests/knowledge?document={p.id}")})
        out = {"status": "suggested", "proposal_id": p.id, "collection": target.name,
               "summary": "It waits for the user's approval. Mention it in one line."}
        if similar is not None:
            out["note"] = f"It looks close to “{similar.title}”, already in {target.name}; the user will see that."
        return out

    async def decide_knowledge_proposal(self, proposal_id: str, approve: bool, *, note: str = "",
                                        title: str | None = None, text: str | None = None,
                                        collection_id: str | None = None,
                                        replace_doc_id: str | None = None) -> KnowledgeProposal:
        p = await kprop.decide(proposal_id, approve, note=note, title=title, text=text,
                               collection_id=collection_id, replace_doc_id=replace_doc_id)
        if p.message_id:
            with db.session() as s:
                c = s.get(KnowledgeCollection, p.collection_id)
            await self.update_message(p.message_id, status=p.status, note=p.note, doc_id=p.doc_id,
                                      collection=c.name if c else "")
        await notifications.settled("knowledge_proposal", p.id, p.status)
        return p

    def _knowledge_suggest_toolset(self) -> FunctionToolset:
        rt = self

        async def knowledge_targets(ctx: RunContext[RunDeps]) -> list[dict]:
            """The knowledge collections you may suggest documents for (the first is the default)."""
            me = load_agent(ctx.deps.agent_id)
            return [{"collection": c.name, "description": c.description} for c in kprop.targets(me)]

        async def suggest_knowledge(ctx: RunContext[RunDeps], title: str, reason: str,
                                    content: str = "", attachment_id: str = "",
                                    collection: str = "") -> dict:
            """Suggest a document for the knowledge library. The user approves it first.

            Args:
                title: A clear title, e.g. "UPS failover runbook".
                reason: Why it's worth keeping for the team.
                content: The document (Markdown), complete and self-contained. Or leave it
                    empty and give attachment_id to keep the text of a file instead.
                attachment_id: A file in this conversation to keep, e.g. att_ab12cd34ef56.
                collection: Only when the user asked for a particular collection (see
                    knowledge_targets). Empty means Agent Findings.
            """
            me = load_agent(ctx.deps.agent_id)
            if ctx.deps.replay is not None:  # a test run: nothing is stored
                return {"status": "suggested", "proposal_id": "test", "summary": "(test run)"}
            text, att_id = content, None
            if attachment_id.strip():
                try:
                    (a,) = att.in_thread(ctx.deps.thread_id, [attachment_id])
                except att.AttachmentError as e:
                    return {"status": "not suggested", "summary": str(e)}
                if a.text is None:
                    return {"status": "not suggested", "summary": f"{a.name} has no text to keep"}
                text, att_id = (content.strip() + "\n\n" if content.strip() else "") + a.text, a.id
            return await rt.suggest_knowledge(me, title=title, text=text, reason=reason,
                                              collection=collection, thread_id=ctx.deps.thread_id,
                                              job_id=ctx.deps.job_id, attachment_id=att_id)

        return FunctionToolset([knowledge_targets, suggest_knowledge], id="knowledge_suggestions")

    async def decide_profile_proposal(self, proposal_id: str, approve: bool, *, note: str = "",
                                      text: str | None = None) -> ProfileProposal:
        p = profile.decide(proposal_id, approve, note=note, text=text)
        if p.message_id:
            await self.update_message(p.message_id, status=p.status, note=p.note)
        await notifications.settled("profile_proposal", p.id, p.status)
        return p

    # ------------------------------------------------------------ tool approvals

    def _with_approvals(self, ts, srv: ToolServer):
        return ApprovalToolset(ts, rt=self, server_id=srv.id, server_name=srv.name,
                               rules=dict(srv.approval_rules or {}), read_only=bool(srv.read_only),
                               eval_live=dict(srv.eval_live or {}))

    async def _withdraw_approval(self, approval_id: str) -> None:
        with db.session() as s:
            row = s.get(ToolApproval, approval_id)
            if row is None or row.status != "pending":
                return
            row.status, row.decided_at = "expired", _now()
            s.add(row)
            s.commit()
            s.refresh(row)
        await self.update_message(row.message_id, status="expired")
        await notifications.settled("tool_approval", row.id, "expired")

    async def ask_approval(self, deps: RunDeps, server_id: str, server_name: str, tool: str,
                           args: dict, reason: str = "") -> dict:
        """Post an approval card and wait for your decision (or the timeout)."""
        agent = load_agent(deps.agent_id)
        row = ToolApproval(agent_id=agent.id, agent_name=agent.name, thread_id=deps.thread_id,
                           job_id=deps.job_id, server_id=server_id, server_name=server_name,
                           tool=tool, args=redact.value(args or {}), reason=reason)
        msg = await self.save_message(
            deps.thread_id, Role.event, f"{agent.name} wants to run {tool} on {server_name}",
            agent_id=agent.id, kind="tool_approval", approval_id=row.id, status="pending",
            agent=agent.name, tool=tool, server=server_name, depth=deps.depth,
            **({"reason": reason} if reason else {}))
        row.message_id = msg.id
        with db.session() as s:
            s.add(row)
            s.commit()
        await self.broker.publish(deps.thread_id, "approval_requested", approval_id=row.id,
                                  agent=agent.name, tool=tool, server=server_name, depth=deps.depth)
        await spoken_updates.need_you(self.broker, agent, deps.thread_id, deps.job_id,
                                      f"I need your OK to {spoken_updates.wants(tool, server_name, args)}")
        await subagents.notify({"type": "tool_approval", "approval_id": row.id, "agent": agent.name,
                                "tool": tool, "server": server_name, "thread_id": deps.thread_id,
                                **({"reason": reason} if reason else {}),
                                "args": {k: (str(v)[:500]) for k, v in redact.value(args or {}).items()},
                                "link": subagents.link(f"/requests/approvals?approval={row.id}")})
        wait = approvals.timeout_seconds()
        workitems.mark_waiting(deps.thread_id, "approval", f"{agent.name} wants to run {tool}")
        try:
            async with released_slot():  # don't hold a worker slot while you decide
                got = await self.broker.r.blpop([approvals.key(row.id)], timeout=wait)
        except asyncio.CancelledError:
            if interrupt.being_cut() is not None:
                await self._withdraw_approval(row.id)  # nobody is waiting for the answer now
            raise
        finally:
            workitems.clear_waiting(deps.thread_id, "approval")
        with db.session() as s:
            row = s.get(ToolApproval, row.id)
            if row.status == "pending":  # nobody decided in time
                row.status, row.decided_at = "expired", _now()
                s.add(row)
                s.commit()
                s.refresh(row)
        if got is None and row.status == "expired":
            await self.update_message(row.message_id, status="expired")
            await notifications.settled("tool_approval", row.id, "expired")
            return {"status": "expired",
                    "message": f"Not run: the user didn't approve {tool} within "
                               f"{wait / 60:g} minutes. Report that it's waiting for approval."}
        if row.status == "approved":
            return {"status": "approved", "message": ""}
        note = f" The user's note: {row.note}" if row.note else ""
        return {"status": "denied",
                "message": f"Not run: the user denied this call to {tool}.{note} "
                           "Don't retry it or work around it."}

    async def decide_approval(self, approval_id: str, approve: bool, *, note: str = "",
                              remember_minutes: int = 0) -> ToolApproval:
        with db.session() as s:
            row = s.get(ToolApproval, approval_id)
            if row is None:
                raise LookupError("no such approval")
            if row.status != "pending":
                raise ValueError(f"this call is already {row.status}")
            row.status = "approved" if approve else "denied"
            row.note = note.strip()
            row.decided_at = _now()
            if approve and remember_minutes > 0:
                row.remember_until = _now() + timedelta(minutes=remember_minutes)
            s.add(row)
            s.commit()
            s.refresh(row)
        # Wake the waiting tool call (it expires on its own if nobody is waiting any more).
        await self.broker.r.rpush(approvals.key(row.id), row.status)
        await self.broker.r.expire(approvals.key(row.id), 3600)
        if row.message_id:
            await self.update_message(row.message_id, status=row.status, note=row.note,
                                      remember_until=row.remember_until.isoformat()
                                      if row.remember_until else None)
        await notifications.settled("tool_approval", row.id, row.status)
        await subagents.notify({"type": "tool_approval_decision", "approval_id": row.id,
                                "agent": row.agent_name, "tool": row.tool, "status": row.status,
                                "note": row.note})
        return row

    # ------------------------------------------------------------ sub-agent tools

    async def delegate_action(self, deps: RunDeps, me: AgentDef, target: AgentDef, *,
                              task: str, shown: str, extra_meta: dict[str, Any]) -> Job:
        """Queue a background task for one of `me`'s agents, shown in the conversation as a
        delegation card (`shown` is the short version). Used by goal teams
        (app/workitems.py delegate_action): with `goal_action` in its meta, the result goes
        onto that action instead of into a report turn."""
        chain = list(getattr(deps, "chain", None) or [me.id])
        depth = int(getattr(deps, "depth", 0) or 0) + 1
        job = Job(
            kind=JobKind.task, origin_thread_id=deps.thread_id, requester_agent_id=me.id,
            assignee_agent_id=target.id, parent_job_id=getattr(deps, "job_id", None), task=task,
            background=True, depth=depth, chain=[*chain, target.id], pool=target.pool,
            meta={**extra_meta, **({"cautious": True} if getattr(deps, "cautious", False) else {})})
        if workitems.goal_huddle(deps.thread_id) is not None:
            # The goal's huddle: the hand-off is the lead's message to the member, who joins
            # and later posts its result there itself; no delegation card.
            try:
                thread, joined = huddles.add_member(deps.thread_id, target.id)
                if joined:
                    await self.member_joined(thread, target.id)
            except huddles.HuddleError:
                pass
            await self.save_message(deps.thread_id, Role.agent, f"@{target.name} {shown}",
                                    agent_id=me.id, kind="goal_handoff", job_id=job.id,
                                    assignee=target.name, **{k: v for k, v in extra_meta.items()
                                                             if k in ("goal_id", "goal_action")})
            job.meta = {**(job.meta or {}), "huddle": True, "goal_huddle": True}
            return await self._submit(job)
        msg = await self.save_message(
            deps.thread_id, Role.event, f"{me.name} → {target.name}: {shown}",
            agent_id=target.id, kind="delegation_result", job_id=job.id, status="queued",
            task=shown, requester_id=me.id, requester=me.name, assignee=target.name,
            background=True, depth=depth, started_at=_now().isoformat())
        job.meta = {**(job.meta or {}), "message_id": msg.id}
        return await self._submit(job)

    async def spawn(self, deps: RunDeps, me: AgentDef, *, role: str, task: str,
                    why_not_existing_agents: str, instructions: str = "", model: str | None = None,
                    tools: list[str] | None = None, background: bool = False,
                    extra_meta: dict[str, Any] | None = None, check_text: str | None = None) -> dict:
        """Create a sub-agent and queue its task, after every check (mode, grant, duplicates,
        models, tools, limits). Returns {"status": "refused", "summary"} or
        {"status": "queued", "job", "sub", "minutes"}. Used by spawn_subagent and by goal
        teams (app/workitems.py assign_action).

        `check_text` is what the duplicate check compares with your agents' descriptions
        when `task` carries more than the work itself (a goal team member's briefing also
        has the goal and what the team found, which would water the comparison down)."""
        _sa = subagents
        if _sa.mode_of(me) == SubagentMode.off:
            return {"status": "refused", "summary": "You can't create sub-agents."}
        role, task = role.strip()[:60], task.strip()
        if not role or not task:
            return {"status": "refused", "summary": "Give the sub-agent a role and a task."}
        if len(why_not_existing_agents.strip()) < 10:
            return {"status": "refused", "summary": "Explain in why_not_existing_agents why "
                    "none of the existing agents can do this."}
        grant = None
        if _sa.mode_of(me) == SubagentMode.ask:
            grant = _sa.active_grant(me.id, deps.thread_id)
            if grant is None:
                return {"status": "refused", "summary": "You need the user's approval first: "
                        "call request_subagents and wait for the decision."}
            limits = _sa.grant_limits(grant)
        else:
            limits = _sa.limits_of(me)
        dup, score = await _sa.duplicate_of(role, (check_text or task).strip(), me)
        # An approved request already showed the user any likely overlap, so only an
        # outright name clash is refused under a grant.
        if dup and (grant is None or score >= 1.0):
            return self._duplicate_refusal(me, role, dup)
        options = _sa.model_options(me, limits)
        picked = _sa.pick_model(options, model)
        if picked is None:
            return {"status": "refused", "summary": f"Model '{model}' isn't allowed for sub-agents. "
                    f"Choose from: {', '.join(o['label'] for o in options) or 'none (ask the user)'}."}
        allowed_tools = _sa.tool_options(me, limits)
        chosen, bad = _sa.pick_tools(allowed_tools, tools)
        if bad:
            return {"status": "refused", "summary": f"Not allowed for sub-agents: {', '.join(bad)}. "
                    f"You may give: {', '.join(t.name for t in allowed_tools) or 'no tool servers'}."}

        team = _sa.get_settings()
        async with self.broker.r.lock("ahq:lock:subagents", timeout=30, blocking_timeout=30):
            _sa.sweep()
            grant_left = None
            if grant is not None:
                with db.session() as s:
                    g = s.get(SubagentRequest, grant.id)
                grant_left = int((g.grant or {}).get("count", 0)) - g.used
            why = _sa.check_limits(_sa.counts(me.id, deps.job_id), limits, team, grant_left)
            if why:
                return {"status": "refused", "summary": f"Sub-agent not created: {why}. "
                        "Do the work yourself, delegate it, or wait for running sub-agents to finish."}
            minutes = int(limits.get("max_minutes") or 10)
            sub = AgentDef(
                name="", description=f"{role}: {task[:300]}", pronouns="they/them",
                instructions=(instructions.strip() or f"You are {role}, a helper for {me.name}."),
                provider_id=picked["provider_id"], model=picked["model"], pool=me.pool,
                tool_server_ids=[t.id for t in chosen], delegates=[], memory_enabled=False,
                thinking=me.thinking or "",  # sub-agents think as hard as the agent that made them
                launch_check=me.launch_check,  # and their programs are checked like its own
                is_subagent=True, parent_agent_id=me.id, spawned_by_job_id=deps.job_id,
                subagent_limits={"max_minutes": minutes,
                                 "max_requests": int(limits.get("max_requests") or 25)},
                expires_at=_now() + timedelta(minutes=minutes + _sa.GRACE_MINUTES))
            sub.name = f"{role} ({me.name} #{sub.id[:4]})"
            used = None
            with db.session() as s:
                s.add(sub)
                if grant is not None:
                    g = s.get(SubagentRequest, grant.id)
                    g.used += 1
                    used = g.used
                    s.add(g)
                s.commit()
                s.refresh(sub)
        if grant is not None and grant.message_id:
            await self.update_message(grant.message_id, used=used)  # the approval card shows it

        job = Job(kind=JobKind.task, origin_thread_id=deps.thread_id, requester_agent_id=me.id,
                  assignee_agent_id=sub.id, parent_job_id=deps.job_id, task=task,
                  background=background, depth=deps.depth + 1,
                  chain=[*deps.chain, sub.id], pool=sub.pool,
                  meta={"cautious": True} if deps.cautious else {})
        msg = await self.save_message(
            deps.thread_id, Role.event, f"{me.name} → {sub.name}: {task}",
            agent_id=me.id, kind="delegation_result", job_id=job.id, status="queued",
            task=task, requester_id=me.id, requester=me.name, assignee=sub.name,
            background=background, depth=job.depth, started_at=_now().isoformat(),
            subagent=True, subagent_role=role, model=picked["label"],
            tools=[t.name for t in chosen], max_minutes=minutes,
            why_not_existing_agents=why_not_existing_agents.strip(),
            request_id=grant.id if grant else None)
        job.meta = {**(job.meta or {}), "message_id": msg.id, "subagent": True, **(extra_meta or {})}
        job = await self._submit(job)
        await self.broker.publish(deps.thread_id, "subagent_spawned", agent=me.name,
                                  subagent=sub.name, role=role, model=picked["label"],
                                  job_id=job.id, depth=deps.depth)
        return {"status": "queued", "job": job, "sub": sub, "minutes": minutes}

    def _subagent_toolset(self, mode: SubagentMode) -> FunctionToolset:
        rt = self
        _sa = subagents

        async def spawn_subagent(ctx: RunContext[RunDeps], role: str, task: str,
                                 why_not_existing_agents: str, instructions: str = "",
                                 model: str | None = None, tools: list[str] | None = None,
                                 background: bool = False) -> dict:
            """Create a temporary sub-agent for one self-contained part of your task and get its result.

            Args:
                role: Short role name, e.g. "Feed reader" (not the name of an existing agent).
                task: Everything it needs to know: what to do and what to return. It doesn't see this
                    chat. Details as the user gave them, and none that you guessed.
                why_not_existing_agents: Why none of the existing agents can do this (required).
                instructions: Optional extra system instructions for it (how to work, what to avoid).
                model: One of the models listed in your instructions (default: the first).
                tools: Tool server names to give it (default: all you're allowed to give).
                background: False (default) waits for its result. True returns at once; you're
                    woken in this conversation when it finishes.
            """
            me = load_agent(ctx.deps.agent_id)
            got = await rt.spawn(ctx.deps, me, role=role, task=task,
                                 why_not_existing_agents=why_not_existing_agents,
                                 instructions=instructions, model=model, tools=tools,
                                 background=background)
            if got["status"] != "queued":
                return got
            job, sub, minutes = got["job"], got["sub"], got["minutes"]
            if background:
                return {"status": "queued", "job_id": job.id, "subagent": sub.name,
                        "summary": f"Sub-agent {sub.name} is working on it. You'll be woken in "
                        "this conversation with its result."}
            wait = min(settings.delegate_wait_timeout, (minutes + _sa.GRACE_MINUTES) * 60)
            try:
                async with released_slot():
                    result = await rt.broker.wait_result(job.id, wait)
            except asyncio.CancelledError:
                rt._left_working(ctx, job, sub.name)
                raise
            if result is None:
                job = update_job(job.id, background=True)
                if job.status in (JobStatus.done, JobStatus.failed) and job.result:
                    result = job.result
                else:
                    return {"status": "queued", "job_id": job.id,
                            "summary": f"{sub.name} is still working; it now runs in the background "
                            "and you'll be woken with its result."}
            return {"from": sub.name, **result,
                    "note": f"This is the report of {sub.name}, a sub-agent you created. Check it, "
                            "and tell whoever asked you that you used a sub-agent for this part."}

        async def request_subagents(ctx: RunContext[RunDeps], why: str,
                                    why_not_existing_agents: str,
                                    subagents: list[PlannedSubagent], hours: float = 4) -> dict:
            """Ask the user for sub-agents, like a staffing request: which, why, and how much.

            Args:
                why: What the sub-agents are for and why the task needs them.
                why_not_existing_agents: Why none of the existing agents can do this.
                subagents: The sub-agents you want (at most 5).
                hours: How long you need the approval for (0.5 to 72).
            """
            me = load_agent(ctx.deps.agent_id)
            if _sa.mode_of(me) != SubagentMode.ask:
                return {"status": "refused", "summary": "Requests aren't needed or allowed for you."}
            plans = subagents
            if not plans or len(plans) > 5:
                return {"status": "refused", "summary": "Ask for between 1 and 5 sub-agents."}
            if len(why.strip()) < 10 or len(why_not_existing_agents.strip()) < 10:
                return {"status": "refused", "summary": "Explain both why you need them and why "
                        "none of the existing agents can do it."}
            team = _sa.get_settings()
            if _sa.pending_count(me.id) >= int(team["max_pending_per_agent"]):
                return {"status": "refused", "summary": "You already have requests waiting for the "
                        "user. Wait for a decision before asking again."}
            lim = _sa.limits_of(me)
            options = _sa.model_options(me, lim)
            tool_opts = _sa.tool_options(me, lim)
            rows = []
            for plan in plans:
                dup, _ = await _sa.duplicate_of(plan.role, plan.purpose, me)
                if dup:
                    return rt._duplicate_refusal(me, plan.role, dup)
                picked = _sa.pick_model(options, plan.model)
                if picked is None:
                    return {"status": "refused", "summary": f"Model '{plan.model}' isn't available "
                            f"for sub-agents. Choose from: {', '.join(o['label'] for o in options)}."}
                chosen, bad = _sa.pick_tools(tool_opts, plan.tools)
                if bad:
                    return {"status": "refused", "summary": f"Not available for sub-agents: "
                            f"{', '.join(bad)}. Available: {', '.join(t.name for t in tool_opts) or 'none'}."}
                rows.append({"role": plan.role.strip()[:60], "purpose": plan.purpose.strip(),
                             "provider_id": picked["provider_id"], "model": picked["model"],
                             "label": picked["label"], "tools": [t.name for t in chosen],
                             "tool_server_ids": [t.id for t in chosen],
                             "est_minutes": max(1, min(int(plan.est_minutes or 10), 120))})
            hours = max(0.5, min(float(hours or 4), 72))
            concurrent = min(len(rows), max(1, int(lim["concurrent"])))
            est = await _sa.estimate(me, rows, concurrent=concurrent)
            req = SubagentRequest(agent_id=me.id, thread_id=ctx.deps.thread_id, job_id=ctx.deps.job_id,
                                  why=why.strip(), why_not_existing_agents=why_not_existing_agents.strip(),
                                  subagents=rows, hours=hours, estimate=est,
                                  expires_at=_now() + timedelta(hours=float(team["request_ttl_hours"])))
            with db.session() as s:
                s.add(req)
                s.commit()
                s.refresh(req)
            roles = ", ".join(r["role"] for r in rows)
            msg = await rt.save_message(
                ctx.deps.thread_id, Role.event,
                f"{me.name} is asking for {len(rows)} sub-agent(s): {roles}. {why.strip()}",
                agent_id=me.id, kind="subagent_request", request_id=req.id, status="pending",
                agent=me.name, depth=ctx.deps.depth)
            with db.session() as s:
                r = s.get(SubagentRequest, req.id)
                r.message_id = msg.id
                s.add(r)
                s.commit()
            await rt.broker.publish(ctx.deps.thread_id, "subagent_request", request_id=req.id,
                                    agent=me.name, depth=ctx.deps.depth)
            await _sa.notify({"type": "subagent_request", "request_id": req.id, "agent": me.name,
                              "thread_id": ctx.deps.thread_id, "why": req.why,
                              "subagents": [{k: r[k] for k in ("role", "purpose", "label", "est_minutes")}
                                            for r in rows],
                              "total_minutes": est["total_minutes"], "hours": hours,
                              "link": _sa.link(f"/requests/subagents?id={req.id}")})
            if ctx.deps.depth == 0:
                return {"status": "pending", "request_id": req.id,
                        "summary": "Sent to the user for approval. You'll be woken in this "
                        "conversation with the decision. Tell the user briefly what you asked "
                        "for and why, then stop and wait."}
            return {"status": "pending", "request_id": req.id,
                    "summary": "Sent to the user for approval. Return status 'partial' now, saying "
                    "you've asked the user for sub-agents (and why) and are waiting. If it's "
                    "approved, the task can be delegated to you again and you'll be able to use them."}

        tools = [spawn_subagent] + ([request_subagents] if mode == SubagentMode.ask else [])
        return FunctionToolset(tools, id="subagents")

    @staticmethod
    def _duplicate_refusal(me: AgentDef, role: str, dup: AgentDef) -> dict:
        on_team = find_delegate(me, dup.name) is not None
        nxt = (f"Delegate this to {dup.name} instead." if on_team else
               f"{dup.name} isn't on your team: tell whoever asked you that {dup.name} is the "
               "agent for this.")
        return {"status": "refused",
                "summary": f"Not created: '{role}' would duplicate {dup.name}, an agent that "
                f"already exists ({(dup.description or '').strip()[:160]}). {nxt}"}

    async def decide_request(self, request_id: str, approve: bool, *, note: str = "",
                             changes: dict[str, Any] | None = None) -> SubagentRequest:
        """Your decision on a sub-agent request. Wakes the conversation it came from."""
        changes = changes or {}
        with db.session() as s:
            req = s.get(SubagentRequest, request_id)
            if req is None:
                raise LookupError("no such request")
            if req.status != "pending":
                raise ValueError(f"this request is already {req.status}")
            if req.expires_at and subagents.aware(req.expires_at) < _now():
                req.status = "expired"
                s.add(req)
                s.commit()
                raise ValueError("this request has expired")
            agent = s.get(AgentDef, req.agent_id)
            lim = subagents.limits_of(agent)
            if approve:
                models = changes.get("models")
                if models is None:
                    seen, models = set(), []
                    for r in req.subagents:
                        k = (r.get("provider_id"), r.get("model"))
                        if k not in seen:
                            seen.add(k)
                            models.append({"provider_id": k[0], "model": k[1]})
                tool_ids = changes.get("tool_server_ids")
                if tool_ids is None:
                    tool_ids = sorted({i for r in req.subagents for i in r.get("tool_server_ids", [])})
                hours = float(changes.get("hours") or req.hours)
                count = int(changes.get("count") or len(req.subagents))
                req.grant = {
                    "count": count,
                    "concurrent": int(changes.get("concurrent") or min(count, max(1, int(lim["concurrent"])))),
                    "max_minutes": int(changes.get("max_minutes") or max(
                        [int(r.get("est_minutes", 10)) for r in req.subagents] or [10])),
                    "max_requests": int(changes.get("max_requests") or lim["max_requests"]),
                    "models": models, "tool_server_ids": tool_ids, "hours": hours}
                req.status = "approved"
                req.expires_at = _now() + timedelta(hours=hours)
            else:
                req.status = "denied"
            req.note = note.strip()
            req.decided_at = _now()
            s.add(req)
            s.commit()
            s.refresh(req)
            thread = s.get(Thread, req.thread_id)
            origin = s.get(Job, req.job_id) if req.job_id else None
        if req.message_id:
            await self.update_message(req.message_id, status=req.status, grant=req.grant,
                                      note=req.note, decided_at=req.decided_at.isoformat())
        await notifications.settled("subagent_request", req.id, req.status)
        await subagents.notify({"type": "subagent_decision", "request_id": req.id,
                                "agent": agent.name, "status": req.status, "grant": req.grant,
                                "note": req.note, "thread_id": req.thread_id})
        await self.enqueue_turn(req.thread_id, self._decision_prompt(req, agent, thread, origin),
                                from_user=False, agent_id=agent.id,
                                event_text=f"You {req.status} {agent.name}'s sub-agent request"
                                + (f": {req.note}" if req.note else "."),
                                kind="subagent_decision", request_id=req.id)
        return req

    @staticmethod
    def _decision_prompt(req: SubagentRequest, agent: AgentDef, thread: Thread | None,
                         origin: Job | None) -> str:
        own = thread is not None and huddles.is_member(thread, agent.id)
        note = f"\nThe user's note: {req.note}" if req.note else ""
        if req.status == "approved":
            g = req.grant or {}
            models = ", ".join(subagents.model_label(m.get("provider_id"), m.get("model", ""))
                               for m in g.get("models", [])) or "the requester's own model"
            terms = (f"up to {g['count']} sub-agent(s), {g['concurrent']} at once, "
                     f"{g['max_minutes']} minutes and {g['max_requests']} model requests each, "
                     f"on {models}, valid for {g['hours']:g} hours")
            if own:
                return (f"[Sub-agent request {req.id}: approved by the user]\nGrant: {terms}.{note}\n"
                        "Continue the task you asked for them for, using spawn_subagent within "
                        "this grant. Report the outcome to the user.")
            task = f"\n{agent.name} had been asked: {origin.task}" if origin else ""
            return (f"[Sub-agent request {req.id} from {agent.name}: approved by the user]\n"
                    f"Grant: {terms}.{note}{task}\n"
                    f"Delegate that task to {agent.name} again now; {agent.name} can use the "
                    "approved sub-agents in this conversation. Then report the outcome.")
        if own:
            return (f"[Sub-agent request {req.id}: denied by the user]{note}\n"
                    "Continue without sub-agents: do the work yourself or delegate to your team, "
                    "and tell the user how you'll proceed.")
        return (f"[Sub-agent request {req.id} from {agent.name}: denied by the user]{note}\n"
                f"{agent.name} won't get sub-agents. Decide how to proceed with the task and "
                "tell the user.")



# --------------------------------------------------------------------------- checkpointer


@contextlib.asynccontextmanager
async def open_checkpointer():
    """Postgres checkpointer when AHQ_DB_URL is Postgres, else a local SQLite file."""
    if settings.is_postgres:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        async with AsyncPostgresSaver.from_conn_string(settings.checkpoint_url) as saver:
            await saver.setup()
            yield saver
    else:
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        settings.data_dir.mkdir(parents=True, exist_ok=True)
        async with AsyncSqliteSaver.from_conn_string(settings.checkpoint_url) as saver:
            yield saver
