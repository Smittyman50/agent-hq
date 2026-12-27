"""Voice mode: a word now and then while an agent works, and an answer to "how's it going?".

When an agent hands something out ("I'll ask Scarlett") the reply can be a minute away. Without
your eyes on the chat that's silence, so the turn says where it is:

* **From the records, not from a model.** The running jobs, their plans and what each is doing
  right now are known (app/activity.py, app/nextactions.py), so it costs nothing, doesn't wait
  for the agent's model, and can't say anything that isn't so.
* **Not often.** After FIRST seconds of silence, then when there's news (another step, someone is
  done, an approval to give) at most every NEWS seconds. Without news it waits longer each time.
* **Asked, it answers at once** (asks, Runtime.answer_progress). The question doesn't go to the
  agent, so nothing it's doing is interrupted or changed.

An event: {"type": "say_update", "agent_id", "job_id", "text", "voice", "model"}, with "answer":
true when you asked. While you talk or something is being said the page keeps one for a few seconds,
and then leaves it out: it would be old news. An answer waits its turn.

When an agent stops for you (need_you), it says what for, in its own voice, whoever it is: a tool
that needs your approval, or its desktop. That comes as a say_update with "ask": true and is never
left out. The decision stays a tap on the card: "yes" said aloud is answered with that (decides).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from sqlmodel import col, select

from . import activity, db, nextactions, redact, speech, speech_servers
from .models import AgentDef, Job, JobKind, JobStatus, Thread, ToolApproval

log = logging.getLogger(__name__)

TICK = 1.0     # seconds between looks at the clock
FIRST = 10.0   # of silence before the first one, and at least between any two in a chat
NEWS = 15.0    # …before the next, when something changed
SAME = 40.0    # …when nothing did; twice as long each time after
MOST = 160.0
PACE = 11      # characters said in a second, about (seen 2026-12-27: 10 to 12)

LIVE = (JobStatus.queued, JobStatus.running)

# What a tool's name says about the work. Any other tool is just "working on it".
_TOOLS = [(re.compile(p), words) for p, words in (
    (r"search_web|web_search", "searching the web"),
    (r"fetch_page|read_feed|open_url", "reading web pages"),
    (r"search_knowledge|recall", "looking through the notes"),
    (r"run_shell|run_python|run_script|run_with_tools|try_in_terminal", "running commands"),
    (r"read_file|read_document|read_attachment|list_files|look_at_file", "reading files"),
    (r"write_file|edit_file|create_file", "writing files"),
)]


@dataclass
class Doing:
    """What one agent is at. name "": the agent you're talking with."""

    name: str = ""
    step: int = 0
    steps: int = 0
    title: str = ""
    writing: bool = False
    queued: bool = False
    approval: bool = False
    tool: str = ""
    worked: bool = False                              # it used a tool already
    waits_for: list[str] = field(default_factory=list)

    def news(self) -> tuple:
        """What counts as something new. Going from one tool to the next doesn't."""
        return (self.name, self.step, self.writing, self.queued, self.approval, tuple(self.waits_for))

    def say(self, again: bool = False) -> str:
        who = f"{self.name} is" if self.name else "I'm"
        still = "still " if again else ""
        if self.approval:
            return f"{who} {still}waiting for your approval in the chat."
        if self.queued:
            return f"{self.name} hasn't started yet." if self.name else "I haven't started yet."
        if self.waits_for:
            return f"{who} {still}waiting for {_and(self.waits_for)}."
        if self.writing:
            return f"{who} {still}writing it up."
        if self.step:
            title = "" if again or not self.title else f": {self.title}"
            return f"{who} {still}on step {self.step} of {self.steps}{title}."
        if self.tool:
            return f"{who} {still}{self.tool}."
        return f"{who} still {'working on' if self.name or self.worked else 'thinking about'} it."


@dataclass
class Progress:
    me: Doing
    others: list[Doing] = field(default_factory=list)       # working for it now
    done: list[tuple[str, str, bool]] = field(default_factory=list)  # (job, name, it went well)
    seconds: float = 0.0                                     # since the turn began
    back: float = 0.0                                        # since the last of them finished

    def news(self) -> tuple:
        return (self.me.news(), tuple(d.news() for d in self.others), tuple(j for j, _, _ in self.done))

    def say(self, *, again: bool = False, told: Iterable[str] = (), long: bool = False) -> str:
        """again: nothing changed since the last one. told: finished jobs it has said already.
        long: you asked, so say how long it has been too."""
        new = [(name, ok) for job, name, ok in self.done if job not in set(told)]
        out = []
        if good := _once(n for n, ok in new if ok):
            out.append(f"{_and(good)} {'is' if len(good) == 1 else 'are'} done.")
        if bad := _once(n for n, ok in new if not ok):
            out.append(f"{_and(bad)} couldn't finish.")
        if self.others:
            if self.me.approval:
                out.append(self.me.say(again))
            # One you have to act on comes first.
            for d in sorted(self.others, key=lambda d: not d.approval)[:2]:
                out.append(d.say(again))
            if more := len(self.others) - 2:
                if more > 0:
                    out.append(f"{more} more {'is' if more == 1 else 'are'} working too.")
        elif out and not (self.me.approval or self.me.step):
            out.append("I'm putting the answer together.")
        else:
            out.append(self.me.say(again))
        minutes = round(self.seconds / 60)
        if (again or long) and minutes:
            out.append(f"It's been about {'a minute' if minutes == 1 else f'{minutes} minutes'}.")
        return " ".join(out)


def _once(names: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(names))


def _and(names: list[str]) -> str:
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _title(text: str, most: int = 80) -> str:
    """A step's title as the end of a sentence."""
    t = " ".join(speech.speakable(text).split()).rstrip(" .!:;")
    if len(t) > most:
        t = t[:most].rsplit(" ", 1)[0].rstrip(" ,;:-")
    return t[:1].lower() + t[1:] if t[1:2].islower() else t


def _tool(name: str) -> str:
    return next((words for p, words in _TOOLS if p.search(name or "")), "")


async def _doing(r: Any, job: Job, name: str, approvals: set[str], helpers: list[str]) -> Doing:
    d = Doing(name=name, queued=job.status == JobStatus.queued, approval=job.id in approvals, waits_for=helpers)
    plan = await nextactions.load(r, job.id)
    if plan and plan.get("status") in ("working", "writing"):
        steps = [s for s in plan["steps"] if s["status"] != "replaced"]
        at = next((i for i, s in enumerate(steps) if s["status"] == "running"), None)
        d.writing = plan["status"] == "writing"
        if at is not None and not d.writing:
            d.step, d.steps, d.title = at + 1, len(steps), _title(steps[at]["title"])
    state, detail, last = await r.hmget(f"{activity.P}job:{job.id}", "state", "detail", "last_tool")
    d.worked = bool(last)
    d.tool = _tool(detail if state == "tool" else last or "")
    return d


async def look(r: Any, job: Job) -> Progress:
    """Where a turn is: what its agent does, and those working for it."""
    with db.session() as s:
        first = list(s.exec(select(Job).where(Job.parent_job_id == job.id).order_by(col(Job.created_at))).all())
        ids = [j.id for j in first]
        second = list(s.exec(select(Job).where(col(Job.parent_job_id).in_(ids), col(Job.status).in_(LIVE))).all()) if ids else []
        family = [job.id, *ids, *(j.id for j in second)]
        approvals = set(s.exec(select(ToolApproval.job_id).where(
            col(ToolApproval.job_id).in_(family), ToolApproval.status == "pending")).all())
        who = {a.id: a.name for a in s.exec(select(AgentDef).where(
            col(AgentDef.id).in_({j.assignee_agent_id for j in (*first, *second)}))).all()}
    name = lambda j: who.get(j.assignee_agent_id, "Another agent")  # noqa: E731
    others = []
    for j in (j for j in first if j.status in LIVE):
        helpers = [x for x in second if x.parent_job_id == j.id]
        d = await _doing(r, j, name(j), approvals, _once(name(x) for x in helpers))
        others.append(d)
        others += [Doing(name=name(x), approval=True) for x in helpers if x.id in approvals]
    now = datetime.now(timezone.utc)
    since = lambda t: (now - (t if t.tzinfo else t.replace(tzinfo=timezone.utc))).total_seconds()  # noqa: E731
    return Progress(
        me=await _doing(r, job, "", approvals, []), others=others,
        done=[(j.id, name(j), j.status == JobStatus.done and (j.result or {}).get("status") != "failed")
              for j in first if j.status not in LIVE],
        seconds=since(job.started_at or job.created_at),
        back=min((since(j.finished_at) for j in first if j.finished_at), default=0.0))


async def send(broker: Any, job: Job, agent: AgentDef, text: str, **more: Any) -> None:
    await _say(broker, job.origin_thread_id, job.id, agent, text, **more)


async def _say(broker: Any, thread_id: str, job_id: str | None, agent: AgentDef, text: str, **more: Any) -> None:
    voice, model = speech_servers.choose(agent.voice, agent.voice_model)
    await broker.draft(thread_id, type="say_update", agent_id=agent.id, job_id=job_id or "",
                       text=text, voice=voice, model=model, **more)


# --------------------------------------------------------------------------- when it needs you

REMIND = 30  # seconds after asking, before an update may say that it's still waiting
_COMMANDS = re.compile(r"run_shell|run_python|run_script|run_with_tools|try_in_terminal")


def _plain(name: str) -> str:
    return " ".join(re.sub(r"[_\-.:/]+", " ", name).split())


def wants(tool: str, server: str, args: dict[str, Any] | None) -> str:
    """What a tool call would do, as the end of "I need your OK to". Only short details are
    said: a command or a text is on the card, and hearing one isn't enough to judge it by."""
    where = f" on {_plain(server)}" if server else ""
    if _COMMANDS.search(tool):
        return f"run a command{where}"
    said = [f"{_plain(k)} {v}" for k, v in (redact.value(args or {})).items()
            if (isinstance(v, int) and not isinstance(v, bool) or isinstance(v, str))
            and 0 < len(str(v)) <= 40 and "\n" not in str(v) and redact.MASK not in str(v)]
    return f"{_plain(tool)}{where}" + (f": {', '.join(said[:2])}" if said else "")


async def need_you(broker: Any, agent: AgentDef, thread_id: str, job_id: str | None, what: str) -> None:
    """An agent waits for you: say so in voice mode. Pages that aren't in it ignore this. Never
    fails the run."""
    try:
        with db.session() as s:
            thread = s.get(Thread, thread_id)
        known = thread is not None and not thread.huddle and thread.agent_id == agent.id
        text = f"{'' if known else f'{agent.name} here. '}{what.rstrip(' .')}. The card is in the chat."
        await _say(broker, thread_id, job_id, agent, text, ask=True)
        await broker.r.set(f"ahq:cooldown:say_update:{thread_id}", "1", ex=REMIND)
    except Exception as e:
        log.warning("couldn't say that %s needs you: %s", agent.name, e)


def waiting(thread_id: str) -> ToolApproval | None:
    """The approval a conversation waits for: the newest."""
    with db.session() as s:
        return s.exec(select(ToolApproval).where(ToolApproval.thread_id == thread_id, ToolApproval.status == "pending")
                      .order_by(col(ToolApproval.created_at).desc())).first()


_DECISION = re.compile(
    r"(?:(?:yes|yeah|yep|yup|sure|ok|okay|alright|fine|no|nope|nah|go ahead|do it|go for it|you can|"
    r"(?:i )?(?:approve|approved|allow|deny|denied|reject|refuse)(?: it| that| this)?|"
    r"(?:don't|do not)(?: do (?:it|that))?|that's (?:ok|okay|fine)|you have my (?:ok|okay|approval))\s*)+"
    r"(?:please|thanks|thank you)?")


def decides(text: str, names: Iterable[str] = ()) -> bool:
    """Whether this says yes or no to something, and nothing else but one of the names."""
    t = " ".join(re.sub(r"[^\w\s']", " ", (text or "").lower().replace("’", "'")).split())
    for name in names:
        t = re.sub(rf"^{re.escape(_plain(name).lower())}\s+|\s+{re.escape(_plain(name).lower())}$", "", t)
    return _DECISION.fullmatch(t) is not None


async def keep_posted(broker: Any, job: Job, agent: AgentDef, said_until: Callable[[], float]) -> None:
    """Runs beside a turn in voice mode until it's cancelled. said_until: when what the agent said
    itself is over (time.monotonic()). Never fails the turn."""
    until, news, wait, told = time.monotonic(), None, SAME, set()
    while True:
        await asyncio.sleep(TICK)
        try:
            quiet = time.monotonic() - max(until, said_until())
            if quiet < (FIRST if news is None else NEWS):
                continue
            p = await look(broker.r, job)
            if p.done and not p.others and p.back < FIRST:
                continue  # all are done, so the answer is likely seconds away: don't hold it up
            again = p.news() == news
            if again and quiet < wait:
                continue
            # Several agents can be at work in a huddle: one of them speaks.
            if not await broker.try_cooldown(f"say_update:{job.origin_thread_id}", int(FIRST)):
                continue
            text = p.say(again=again, told=told)
            await send(broker, job, agent, text)
            wait = min(wait * 2, MOST) if again else SAME
            news, told = p.news(), {j for j, _, _ in p.done}
            until = time.monotonic() + len(text) / PACE
        except Exception as e:
            log.warning("no spoken update for job %s: %s", job.id, e)


# --------------------------------------------------------------------------- when you ask

_LEAD = r"(?:(?:hey|hi|so|ok|okay|and|well|um|uh|alright|just|sorry)\s+)*"


def asks(text: str, names: Iterable[str] = ()) -> bool:
    """Whether this only asks how it's going. `names`: the agents at work. Anything more in it
    ("how's it going with the backup server?") is for the agent."""
    t = " ".join(re.sub(r"[^\w\s']", " ", (text or "").lower().replace("’", "'")).split())
    if not t or len(t) > 100:
        return False
    known = [" ".join(re.sub(r"[^\w\s']", " ", n.lower()).split()) for n in names]
    name = "|".join(re.escape(n) for n in sorted(filter(None, known), key=len, reverse=True)) or r"(?!)"
    it = rf"(?:it|that|this|things|everything|she|he|they|you|we|{name})"
    whole = (
        rf"how(?:'s|s| is| are) {it} (?:going|coming|coming along|looking|doing|getting on|getting along)",
        rf"how far (?:along )?(?:are|is) {it}(?: along)?",
        r"what(?:'s|s| is) (?:the|your) (?:status|progress)",
        r"(?:is there |do you have |have you got |got )?(?:any|an) (?:updates?|progress|news|luck)",
        r"(?:(?:can|could) (?:you|i) )?(?:give me |get |have )(?:a |an )?(?:quick )?(?:status |progress )?(?:update|report)",
        r"(?:status|progress)(?: update| report)?",
        rf"(?:are|is) {it} (?:still )?(?:there|working|working on (?:it|that|this)|on it|done|finished|(?:almost|nearly) (?:done|finished|there))",
        r"what(?:'s|s| is) (?:happening|going on|taking so long)",
        rf"what(?:'s|s| is| are) {it} (?:doing|working on|up to)",
        r"how (?:much longer|long)(?: (?:will|is) (?:it|this|that)(?: going to)?(?: take)?)?",
    )
    tail = rf"(?:\s+(?:so far|now|right now|there|over there|yet|please|with (?:it|that|this)|on (?:it|that|this)|{name}))*"
    return re.fullmatch(rf"{_LEAD}(?:(?:{name})\s+)?{_LEAD}(?:{'|'.join(whole)}){tail}", t) is not None


def turns(thread_id: str) -> list[tuple[Job, AgentDef]]:
    """The turns running in a conversation, one per agent: a second waits for the first."""
    out: dict[str, tuple[Job, AgentDef]] = {}
    with db.session() as s:
        for job in s.exec(select(Job).where(Job.origin_thread_id == thread_id, Job.kind == JobKind.turn,
                                            Job.status == JobStatus.running).order_by(col(Job.created_at))).all():
            agent = s.get(AgentDef, job.assignee_agent_id)
            if agent is not None:
                out.setdefault(agent.id, (job, agent))
    return list(out.values())
