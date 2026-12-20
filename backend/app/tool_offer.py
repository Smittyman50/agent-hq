"""Tools on demand: offer each model call only the tools the agent is likely to use.

Every tool an agent has goes to the model on every request, definition and all. A browsing
agent on a desktop had 64 (about 7,600 tokens) re-read on each of 315 requests in one job
(2026-12-13), and called 20 of them; a local model spends most of its time reading the
prompt, so that was a good part of the job's 43 minutes.

So, on each request:

* **Offered up front:** the tools the agent called in its recent jobs (from the tool calls
  kept with each job, see save_trace), and any tool its instructions name in backticks
  (`delegate`, `look`, `ask_user_to_take_over`...), since the rules tell it to call them.
  An agent with too little history to go by gets everything, as before.
* **Loaded on demand:** everything else. `load_tools` names them (exact names, so a small
  model doesn't have to guess search words); a tool it loads stays offered for the rest of
  the job, every step included. A model that calls a tool that isn't loaded gets it
  loaded for its next try, instead of being stuck on "unknown tool".
* **Housekeeping** (proposing goals, skills and knowledge, alerts, memory edits) is on
  demand in next-action steps and delegated tasks, even when named in the instructions,
  unless the agent has used it before. In a chat turn it's always offered, as before.

Test runs (evals, replaying a recording) and AHQ_TOOLS_ON_DEMAND=0 offer everything.
"""

from __future__ import annotations

import dataclasses
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from pydantic_ai import FunctionToolset, RunContext
from pydantic_ai.messages import ModelRequest
from pydantic_ai.tools import ToolDefinition
from sqlmodel import col, select

from . import db
from .config import settings
from .models import Job

log = logging.getLogger("agent_hq.tool_offer")

LOAD = "load_tools"
HISTORY_JOBS = 40     # the agent's most recent jobs with tool calls that count as "recent"
MIN_HISTORY = 5       # fewer jobs with tool calls than this: offer everything
HISTORY_DAYS = 30
CACHE_S = 300         # how long one agent's recent tools are reused before asking the DB again

# Agent HQ's own tools that are about the system rather than the task in hand.
HOUSEKEEPING = frozenset({
    "propose_goal", "propose_skill", "suggest_knowledge", "knowledge_targets",
    "send_alert", "remember", "forget", "confirm",
})

_NAMED = re.compile(r"`([A-Za-z][\w.-]*)(?:`|\()")
_cache: dict[str, tuple[float, frozenset[str] | None]] = {}


def forget_cache(agent_id: str | None = None) -> None:
    if agent_id is None:
        _cache.clear()
    else:
        _cache.pop(agent_id, None)


def recent_tools(agent_id: str) -> frozenset[str] | None:
    """The tools the agent called in its recent jobs, or None when it has too little
    history to go by (a new agent: everything is offered)."""
    now = time.monotonic()
    hit = _cache.get(agent_id)
    if hit and now - hit[0] < CACHE_S:
        return hit[1]
    since = datetime.now(timezone.utc) - timedelta(days=HISTORY_DAYS)
    used: set[str] = set()
    counted = 0
    try:
        with db.session() as s:
            jobs = s.exec(select(Job).where(Job.assignee_agent_id == agent_id,
                                            col(Job.created_at) >= since)
                          .order_by(col(Job.created_at).desc()).limit(HISTORY_JOBS * 3)).all()
        for job in jobs:
            trace = (job.meta or {}).get("trace") or []
            names = {t.get("tool") for t in trace if isinstance(t, dict) and t.get("tool")}
            if not names:
                continue
            used |= names
            counted += 1
            if counted >= HISTORY_JOBS:
                break
    except Exception as e:  # never stop a run over this: offer everything
        log.warning("couldn't read %s's recent tools: %s", agent_id, e)
        return None
    out = frozenset(used) if counted >= MIN_HISTORY else None
    _cache[agent_id] = (now, out)
    return out


def named_in(text: str) -> frozenset[str]:
    """Tool names the instructions tell the agent to use (`name` or `name(...)`)."""
    return frozenset(_NAMED.findall(text or ""))


@dataclasses.dataclass
class Offer:
    """What one agent run offers up front."""

    recent: frozenset[str] | None      # None: too little history, offer everything
    named: frozenset[str] = frozenset()  # named in the instructions
    working: bool = False              # a next-action step or a delegated task

    def up_front(self, name: str) -> bool:
        if name in HOUSEKEEPING:
            # In chat, as before. In a step or task, only if the agent has used it.
            return not self.working or (self.recent is not None and name in self.recent)
        if self.recent is None:
            return True
        return name in self.recent or name in self.named


def _asked_for_hidden(ctx: RunContext, hidden: set[str]) -> set[str]:
    """Hidden tools the model just tried to call. The call is answered with a retry (a
    retried tool return in pydantic-ai 2.76, a retry prompt before) named for the tool."""
    messages = getattr(ctx, "messages", None) or []
    if not messages or not hidden:
        return set()
    return {p.tool_name for m in messages[-4:] if isinstance(m, ModelRequest) for p in m.parts
            if getattr(p, "tool_name", None) in hidden}


def prepare(offer: Offer):
    """The PrepareTools function for one run (see the module docstring)."""
    async def _prepare(ctx: RunContext, tool_defs: list[ToolDefinition]) -> list[ToolDefinition]:
        deps = ctx.deps
        if not settings.tools_on_demand or getattr(deps, "replay", None) is not None:
            return [td for td in tool_defs if td.name != LOAD]
        loaded: set[str] = deps.loaded_tools
        loaded |= _asked_for_hidden(ctx, deps.hidden_tools)
        shown, hidden = [], []
        for td in tool_defs:
            if td.name == LOAD:
                continue
            (shown if td.name in loaded or offer.up_front(td.name) else hidden).append(td)
        deps.hidden_tools = {td.name for td in hidden}
        deps.shown_tools = {td.name for td in shown}
        load = next((td for td in tool_defs if td.name == LOAD), None)
        if hidden and load is not None:
            names = ", ".join(sorted(td.name for td in hidden))
            shown.append(dataclasses.replace(load, description=(
                f"{load.description or ''} Tools you have that aren't loaded yet: {names}.").strip()))
        return shown
    return _prepare


def resolve(name: str, names: set[str], every: set[str] | None = None) -> str | None:
    """The tool a model meant by `name`, among `names`. Exact names first; then, since a
    server's tools carry its prefix (workbench-1_try_in_terminal) and the model often leaves
    it off (seen 2026-12-20: Hi-Tech was told he didn't have try_in_terminal and built a
    tester of his own), the one tool that is that name behind a prefix other tools share
    too, among `every` tool the agent has (a server's prefix, not part of a tool's own
    name). Case, spaces and dashes aside. None when no tool fits, or more than one."""
    name = name.strip()
    if name in names:
        return name
    key = re.sub(r"[\s-]+", "_", name.lower()).strip("_")
    if not key:
        return None
    every = {n.lower() for n in (every or names)}

    def fits(n: str) -> bool:
        low = n.lower()
        if re.sub(r"-", "_", low) == key:
            return True
        if not low.endswith("_" + key) or len(low) == len(key) + 1:
            return False
        prefix = low[:len(low) - len(key)]  # with its underscore
        return sum(1 for o in every if o.startswith(prefix)) >= 2
    found = [n for n in names if fits(n)]
    return found[0] if len(found) == 1 else None


def toolset() -> FunctionToolset:
    async def load_tools(ctx: RunContext[Any], names: list[str]) -> dict:
        """Load tools you have that aren't loaded yet, by their names, when your task needs
        one. They can be called from your next step on, for the rest of this job."""
        deps = ctx.deps
        want = [str(n).strip() for n in names if str(n).strip()]
        loadable = set(deps.hidden_tools) | set(deps.loaded_tools)
        offered = set(getattr(deps, "shown_tools", ()) or ())
        ok: list[str] = []
        have: list[str] = []
        bad: list[str] = []
        renamed: dict[str, str] = {}
        for n in want:
            if (hit := resolve(n, loadable, loadable | offered)) is not None:
                ok.append(hit)
            elif (hit := resolve(n, offered, loadable | offered)) is not None:
                have.append(hit)
            else:
                bad.append(n)
                continue
            if hit != n:
                renamed[n] = hit
        deps.loaded_tools.update(ok)
        out: dict[str, Any] = {"loaded": ok}
        if have:
            out["already_offered"] = have
            out["note"] = "Those are already yours to call, under these names: call them directly."
        if renamed:
            out["names"] = renamed  # what each was called, so the next call uses the full name
        if bad:
            out["unknown"] = bad
            out["hint"] = ("Those aren't tools you have. The names you can load are in this "
                           "tool's description.")
        return out
    return FunctionToolset([load_tools], id="tools-on-demand")
