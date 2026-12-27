"""Next actions for chat requests: break a request into steps and work them one at a time.

A local model given a big request in one run ("build me a Zork-style game") has to plan,
remember and do everything in one growing context, on one budget of model requests. It
runs out, or loses the thread, and falls back to its cloud model. Given the same request
as a standing goal it does fine, because the goal board breaks the work into next actions
and every turn starts from the card instead of a long transcript. This module brings that
way of working to ordinary requests, without the board or your approval:

1. **Gate.** Short replies, events, reports, goal turns, goal-team actions and sub-agents
   never plan (wants_plan). Everything else gets one quick planning request (no tools,
   less thinking) that answers DIRECT, or a brief of the request plus 2 to
   AHQ_PLAN_MAX_STEPS next actions (draft, parse). Each is one small piece of work with a
   check that shows it's done (SIZE_RULE). It also lists what you asked for, point by point,
   and which step covers each (ASKS). A plan that leaves a point out, has steps that don't
   say when they're done, or has too many, goes back to the planner once (review). Seen
   2026-12-19: "I want it to look like the old one" was in the brief and in no step.
2. **Steps.** Each next action runs as its own focused run on the agent's own model and
   tools, with a fresh request budget and no chat history: just the brief, the plan with
   earlier results, and its own step (step_prompt). Notes go on the job's scratch pad,
   shared by every step. A step that fails falls back to the fallback model for that step
   only (the usual fallback in Runtime._run_agent); the next step is back on the main model.
3. **Replanning.** A step that ends partial or failed, or says "PLAN:" in its result, gets a
   short revise request: KEEP, STOP, or new remaining steps (revise, parse_revision), at most
   AHQ_PLAN_MAX_REVISIONS times per request.
   A message you send while it works is taken between steps: one short request decides
   whether to keep, stop or replace the remaining steps (MESSAGE_RULES, app/steering.py),
   which doesn't count towards that limit. With Send now (app/interrupt.py) the steps in
   progress are cut off and weighed there and then: kept, they carry on where they were.
   A step that turns out too big is split: when its run goes round in circles or uses up its
   requests, the planner breaks what's left of it into smaller steps, and the steps after it
   stay as they were (SPLIT_RULES, split_step). Seen 2026-12-19: one step to redraw a whole
   game's graphics took 2.5 hours and 620 requests, starting over whole each time, while the
   same agent's other steps took 8 to 67. This doesn't count towards the revisions either.
4. **Restarts.** When the worker running a request shuts down (a deploy) or dies, the job
   is picked up again by a worker and carries on with the same plan: finished steps keep
   their results, the interrupted step runs again (told to check what it already made),
   and nothing is planned again (resume). A step that can't reach its tool server is
   tried again after a wait (STEP_RETRIES) instead of failing. Only Stop ends a plan early.
5. **Reply.** A last run with the conversation's history writes the reply (or the
   WorkResult, for a delegated task) from the results (final_prompt). That's what the
   conversation's history keeps, so follow-ups know what was done.

Each agent has a mode (AgentDef.next_actions): auto (default), always, off. AHQ_NEXT_ACTIONS=0
turns planning off everywhere.

Plans live in Valkey while they're worked, like scratch pads, and show live in the chat's
Next actions panel:
  ahq:plan:<job_id>         JSON: the plan (see new_plan)
  ahq:plans:<thread_id>     sorted set: job IDs with a plan in this conversation, by start
Kept while the job runs and AHQ_PAD_TTL_HOURS after it finishes, then they expire. A plan
that finishes (done, partial, failed or stopped; not interrupted, which waits to resume) is
also written to its job row (Job.plan, see keep), so the panel still shows how an old
request was broken up after Valkey's copy is gone (for_thread reads both).
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any

from . import opened
from .config import settings

log = logging.getLogger("agent_hq.nextactions")

MODES = ("auto", "always", "off")
# How an agent takes a task delegated from inside another agent's next action (AgentDef.from_plan).
FROM_PLAN_MODES = ("decide", "one_run")
RUNNING_TTL = 7 * 24 * 3600
MIN_WORDS = 3          # auto: messages shorter than this never plan ("yes", "thanks!")
PLAN_TIMEOUT = 300     # seconds for one planning or revise request (high reasoning takes longer)
PLAN_THINKING = "high"  # the planning level when the agent doesn't set one
# Effort levels in order, for "is the steps' level below the planner's?". "" (the model's
# default) and "on" (the provider's default) aren't on the scale.
ORDER = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
CLIP_RESULT = 1500     # characters of a step's details handed to the steps after it
CLIP_KEPT = 8000       # and kept on the plan, for the reply
# Sources a step or result rests on (a WorkResult's `sources`) are never clipped: a URL or a
# displayed date cut short is useless to whoever has to check it. This many, at most, are
# listed for the final reply; past that the plan keeps them all and the backstop adds them.
MAX_SOURCES = 40
# "replaced": interrupted by a message from you and not carried on with; new steps took over.
FINISHED = ("done", "partial", "failed", "skipped", "stopped", "replaced")
# Plans a job picked up again after a worker restart carries on with (see resume).
UNFINISHED = ("working", "writing", "interrupted")
RESUMABLE = UNFINISHED + ("done", "partial", "failed")  # not "stopped": that was you
STEP_RETRIES = 2       # a step whose tool server can't be reached is tried again this often,
STEP_RETRY_WAIT = 20   # waiting this many seconds more each time (a container being recreated)

# How big a next action is, for every planner prompt. The lower bound matters as much: see
# DIRECT_NESTED for a job cut into 26 steps of under a minute.
SIZE_RULE = """
A next action is small: it makes one thing or finds out one thing, and one check shows it's
done (a test that passes, a file that opens, a question answered with its sources, a service
that responds). Aim for 10 to 30 model requests each. A step that lists several things to make
or find out is several steps: "add the player, the enemies, the menu and the sounds" is four,
and so is "research the vendor's prices, support, security record and rivals". Put first what
others build on, and leave things working after each. Don't go smaller than that either: each
step starts afresh and reads again what it needs, so keep together what belongs to one change,
and the same check over a list of items is one step however long the list."""

PLAN_RULES = """\
You plan next actions for {name}, an AI agent, before it starts on a request.

Decide whether the request needs several separate steps.
{direct_rule}
Otherwise break it into next actions: 2 to {max_steps} concrete steps, in order, each one
something {name} can finish in one focused run with its tools, and each producing something
the next can build on (a file, a finding, a decision). Name the outputs. Ask for a file only
from whoever can make one (an agent with a workbench, as the description below says); from
anyone else ask for the findings in the step's result. Don't add
steps for reading the request, planning, or reporting back: the reply is written after the
last step automatically. Don't turn a detail the user mentions into a conclusion: "it fails on
my laptop" doesn't say it works elsewhere, so a step to find the cause names no cause. Keep names, numbers and codes as they gave them, and
don't add what you think one stands for: if it matters, finding that out is part of a step.
""" + SIZE_RULE.strip() + """
If that makes more than {max_steps} steps, put the most closely related ones together.{parallel_rule}

List under ASKS everything the user asked for, one point per line, close to their words: what it
should do or find out, what it should look or read like, the limits they set, where it has to
work. A quality ("like the original", "short enough for one page", "easy to follow") is a point
like any other, and the easiest to lose. Then end each step with the points it covers. A step
covers a point only if its check would show the point isn't met: for how something looks that's
looking at it, for how it's used that's using it that way, for a fact that's its source.

Reply in exactly this format and nothing else:
BRIEF: <the request in one or two sentences that stand on their own, with anything from the conversation it depends on>
ASKS:
a. <one thing they asked for>
b. <another>
1. <short step title> | <what to do>. Done when: <the one check that shows it's done> | covers: a{after_first}
2. <short step title> | <what to do>. Done when: <the one check that shows it's done> | covers: a, b{after_next}"""

# Added to the planner's rules when the agent's model can run steps side by side (see
# rules_for). It used to be offered as an extra, with no ending in the format to copy, and an
# unmarked step waits for the one before it: qwen4 marked independent research in 2 plans of 6,
# so the other four would have run in turn with slots free (2026-12-22).
PARALLEL_RULE = """
End every step's line with what it needs from the other steps. | after: none means it needs
nothing an earlier step finds or makes: it runs alongside the others, so the work is done
sooner. | after: 1, 3 means it needs what those steps find or make (their numbers). Separate
findings about one topic don't need each other: the reply puts them together. A step that
compares, combines, tests or builds on others comes after them, and so does one that changes a
file another step makes or changes: those must not run alongside each other."""

# The same for replans, which used to lose it: every replaced step ran in turn (seen 2026-12-17,
# a supervisor's added research waited 18 minutes for a step that was waiting for a delegate).
PARALLEL_REPLAN = PARALLEL_RULE + """ The numbers are the ones in
your new list; finished steps needn't be named. A step that only waits for another agent's
result needn't hold up one that doesn't use it."""

# Independent findings get steps too. The rule used to be "only when a later step needs what an
# earlier one finds", which contradicted SIZE_RULE's vendor example (seen 2026-12-22: a scheduled
# news update asking for a war's progress, economic effects, attacks and prospects ran as one run
# of 17 seconds and three opened pages, and gave a two-week-old statement as this week's).
DIRECT_AUTO = """\
Answer DIRECT (that one word) when one focused run handles it: a question, a quick lookup,
a short answer or message, one small change, chit-chat, or a follow-up to the last reply.
The same check over a list of items (open these pages, look these up, test these hosts) is
one run however many items there are: don't make a step per item. Following one item through
(a page, then the PDF or page it links to) is part of checking that item, not a step of its
own.
Plan steps when a later step needs what an earlier one finds or makes, and also when the request
asks for several different findings that each take searching and reading of their own: a step for
each, even when none needs another. "How are the vendor's prices, its security record and its
rivals?" is three, whatever the topic they share. Facts that one page or a lookup or two would
settle together are one run. That it's an update, comes from a schedule, or suits an agent
described as covering a topic in one task doesn't make it one run: go by what it asks for."""

# For a task delegated from inside another agent's next action: it's already one step of a
# plan, and planning it again stacks a plan inside a plan (seen 2026-12-13: a supervisor's
# step delegated research, whose steps delegated page checks, each planned again, one step
# per page: 26 steps averaging under a minute, each a fresh run re-reading everything).
DIRECT_NESTED = """\
This request is already one step of a larger plan: whoever delegated it broke their own work
into next actions and handed this one over. Answer DIRECT (that one word) unless it has
stages where later work depends on what earlier work finds (find the sources, then read
them, then reconcile them). Checking, opening or looking up a list of items the same way is
one run however many items there are, and so is anything one focused run can finish.
Following one item through (a page, then the PDF or page it links to) is part of checking
that item, not a stage: plan only when one item needs what another item turned up."""

DIRECT_ALWAYS = """\
Answer DIRECT (that one word) only for chit-chat or a one-line answer; plan everything else."""

REVISE_RULES = """\
You keep the plan of next actions for {name}, an AI agent working through a request one
step at a time. A step just finished. Decide whether the remaining steps still fit.

Reply with exactly one of:
KEEP
  (go on with the remaining steps as they are)
STOP <why, in one sentence>
  (the request can't be finished: a step it depends on failed and can't be worked around)
or the new remaining steps, numbered from 1, in this format (they replace all remaining steps):
1. <short step title> | <what to do>. Done when: <the one check that shows it's done>{after_first}
At most {max_steps} steps. Don't repeat steps that are done.
""" + SIZE_RULE.strip() + """{parallel_rule}"""

# A step whose run went round in circles or used up its requests (Runtime._split_step).
SPLIT_RULES = """\
You keep the plan of next actions for {name}, an AI agent working through a request one
step at a time. It has made {requests} model requests on one step {why}. Decide whether the step
was too big, and if so break up what's left of it.

Reply WHOLE (that one word) when what's left is one problem that needs another look, such as
a bug whose cause isn't found yet: it then starts this step afresh with what it found.

Otherwise reply with the smaller steps that finish this one, usually 2 to 4, or just one when only
one thing is left. They take its place; the steps after it stay, so don't include those. Leave out
what's already made and works. What it found out is handed to every one of them, so add no step
to find it out again: start with the first thing that can be made, or answered, from it.
""" + SIZE_RULE.strip() + """{parallel_rule}

Reply in exactly this format and nothing else:
1. <short step title> | <what to do>. Done when: <the one check that shows it's done>{after_first}"""


def rules_for(rules: str, *, parallel: bool, replan: bool = False, **values) -> str:
    """One of the planner's rules (PLAN_, REVISE_, SPLIT_ or MESSAGE_RULES), filled in. With
    `parallel`, steps say which others they need, in the rules and in the format they copy."""
    return rules.format(
        **values,
        parallel_rule=(PARALLEL_REPLAN if replan else PARALLEL_RULE) if parallel else "",
        after_first=" | after: none" if parallel else "",
        after_next=" | after: <none, or the numbers of the steps it needs>" if parallel else "")


MAX_PIECES = 6     # of a step that's split; more are folded into the last
MAX_SPLITS = 4     # steps of one plan that may be split
CLIP_FOUND = 6000  # characters of what a split step found out, for the steps that replace it


class Split(BaseException):
    """A step was too big: `steps` finish it. A BaseException, like interrupt.Interrupted, so
    nothing that handles a failing run takes it for one."""

    def __init__(self, steps: list[dict], requests: int, found: str) -> None:
        super().__init__(f"split into {len(steps)} smaller steps")
        self.steps = steps
        self.requests = requests
        self.found = found

# When a message from you arrived while the agent worked (app/steering.py).
MESSAGE_RULES = """\
You keep the plan of next actions for {name}, an AI agent working through a request one
step at a time. The user sent a message while it was working. Adjust the plan to it.

Where the message differs from the request, the message wins; everything else the user asked
for still stands. Go through the plan with the message in mind: which remaining steps are
still right, which need changing, which are no longer needed, and what is missing. A
finished step whose result no longer fits (it used the wrong language, tool or approach)
needs a new step that does it again the new way, using what was already worked out.

Reply in exactly one of these ways:

The new remaining steps, when anything about them changes. They replace all the remaining
steps, so include the ones that stay, reworded to fit the message:
BRIEF: <the request as it now stands, in one or two sentences>
1. <short step title> | <what to do>. Done when: <the one check that shows it's done>{after_first}
2. <short step title> | <what to do>. Done when: <the one check that shows it's done>{after_next}
At most {max_steps} steps. Leave out steps that are done and still fit.
""" + SIZE_RULE.strip() + """{parallel_rule}

KEEP
when every remaining step is still right exactly as written, or none are left and the reply
can answer the message. Every later step and the reply are shown the message.

STOP <why, in one sentence>
only when the user calls the work off and wants nothing in its place ("never mind", "stop",
"cancel that"). A change of mind about how, what or with what is not a STOP: the user still
wants the result, so write the steps that get there."""

# A STOP throws the rest of the plan away, so it's asked about once before it's acted on
# (seen 2026-12-15: "Make it in Go" during a Python build was answered STOP, "cancels the
# remaining steps for the Python version", and the whole rewrite was left to the reply).
STOP_CHECK = """

You answered: STOP {why}
That ends the work: no more steps are run. Check it against the user's message. If they still
want something made, done or found, in any form, STOP is wrong: reply with the new remaining
steps in the format above. Reply STOP again only if they called the work off."""

STEP_RULES = """\
You're working through a request as next actions, one step at a time. This run is one
step: do it completely with your tools, and only it; later steps run after you. Once its "Done
when" check holds, hand in your result, and say how you checked it and what that showed. The
check has to go through the real thing: a test that skips the part in question, or that passes
whatever happens, shows nothing. To fix something reported broken, first make it fail the way
it was reported; if you couldn't, say that the cause is a guess. The plan in
your prompt is your memory of the request: earlier steps' results are in it, their notes are
on your scratch pad (read_notes), and files they made are still where they left them. Write
on your scratch pad anything a later step will need. Don't send files to the user from a step
(create_file, send_from_workbench...) unless this step is the one that delivers them: leave
work files where they are and name them in your result. The reply after the last step sends
the finished files, once. Then return a WorkResult: status done,
partial or failed (work left for a later step doesn't make yours partial); summary: what you
did and what it produced, in a few sentences with file names; details: anything the next steps
need; sources: every page, document or file this step's findings rest on that you actually
opened (exact URL or path, its title, the date it shows, and what it supports), so nobody has
to look them up again. If what you learned changes the plan (a later
step isn't needed, or a new one is), start a line of the summary with "PLAN:" and say how. When
it doesn't, leave "PLAN:" out."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def mode_of(agent) -> str:
    m = (getattr(agent, "next_actions", None) or "auto").lower()
    return m if m in MODES else "auto"


def wants_plan(agent, job, prompt: str, *, replay: Any = None) -> bool:
    """Whether this run may plan at all (no model call): a request from you or a schedule,
    or a delegated task, on an agent with planning on."""
    if not settings.next_actions_enabled or job is None or replay is not None:
        return False
    mode = mode_of(agent)
    if mode == "off" or getattr(agent, "is_subagent", False):
        return False
    meta = job.meta or {}
    kind = getattr(job.kind, "value", job.kind)
    if meta.get("voice"):  # voice mode: you're waiting for it to say something
        return False
    if meta.get("goal_id"):
        # Anything in a goal's conversation, or delegated from it: the goal's board is the
        # plan, and work planned here as next actions would be invisible to it (seen
        # 2026-12-04: "restart the goal" planned as next actions, delegated outside the board).
        return False
    if kind == "turn":
        if meta.get("kind") in ("goal", "mqtt", "webhook") or meta.get("everyone"):
            return False
        # Your messages carry message_id; reports, decisions and wake-ups don't.
        if not meta.get("message_id") and meta.get("kind") != "schedule":
            return False
    elif kind == "task":
        if meta.get("goal_action"):  # one action of a goal already
            return False
    else:
        return False
    if mode == "auto" and len((prompt or "").split()) < MIN_WORDS:
        return False
    return True


# --------------------------------------------------------------------------- parsing

_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)
_STEP = re.compile(r"^\s*(?:[-*]\s*)?(?:step\s*)?(\d{1,2})\s*[.):]\s+(.+?)\s*$", re.I)


def _clean(text: str) -> str:
    text = _THINK.sub("", text or "")
    return text.replace("**", "").replace("`", "")


_AFTER = re.compile(r"(?:^|\|)\s*after\s*:\s*([\w ,]*?)\s*\.?\s*$", re.I)


_COVERS = re.compile(r"\|\s*covers?\s*:\s*([a-z](?:\s*(?:,|and|&)?\s*[a-z])*)\s*\.?\s*(?=\||$)", re.I)
_ASK = re.compile(r"^\s*(?:[-*]\s*)?\(?([a-z])[.):]\s+(.+?)\s*$", re.I)


def _covers(line: str) -> tuple[str, list[str]]:
    """A step's `| covers: a, b`, wherever it is on the line, and the line without it."""
    m = _COVERS.search(line)
    if not m:
        return line, []
    letters = re.findall(r"\b[a-z]\b", re.sub(r"\band\b", ",", m.group(1).lower()))
    return (line[:m.start()].rstrip() + " " + line[m.end():].lstrip()).strip(), letters


def _asks(text: str) -> list[dict]:
    """The points under ASKS, before the first step."""
    out: list[dict] = []
    on = False
    for line in text.splitlines():
        if re.match(r"^\W*ASKS\b", line, re.I):
            on = True
        elif _STEP.match(line):
            break
        elif on and (m := _ASK.match(line)):
            out.append({"id": m.group(1).lower(), "text": m.group(2)})
    return out


def _after(details: str, n: int) -> tuple[str, list[int] | None]:
    """A step's `| after: ...` ending: the earlier steps it needs ([] = none), or None when
    it doesn't say (it waits for the step before it)."""
    m = _AFTER.search(details)
    if not m:
        return details, None
    rest = details[:m.start()].rstrip(" |")
    val = m.group(1).strip().lower()
    if val in ("", "none", "nothing", "-"):
        return rest, []
    nums = sorted({int(x) for x in re.findall(r"\d+", val) if 0 < int(x) < n})
    return rest, nums


def _steps(text: str, max_steps: int) -> list[dict]:
    out: list[dict] = []
    for line in text.splitlines():
        m = _STEP.match(line)
        if not m:
            if out and line.strip() and not line.strip().upper().startswith("BRIEF:"):
                line, covers = _covers(line)
                if covers:
                    out[-1]["covers"] = covers
                    if not line.strip(" |"):
                        continue
                rest, after = _after(line.strip(), out[-1]["n"])
                if after is not None and not rest:  # "| after: 1, 2" on a line of its own
                    out[-1]["after"] = after
                    continue
                out[-1]["details"] = (out[-1]["details"] + " " + line.strip()).strip()
            continue
        # The after: ending first, from the whole line: a planner that writes "Title — what to
        # do | after: none" (one pipe, a dash for the first) would otherwise have it taken for
        # the details and lost, and steps it marked independent ran in turn (2026-12-15).
        body, covers = _covers(m.group(2).strip())
        body, after = _after(body, len(out) + 1)
        title, _, details = body.partition("|")
        if not details:
            for sep in (" — ", " -- ", ": "):
                if sep in title and len(title.split(sep, 1)[0]) <= 80:
                    title, _, details = title.partition(sep)
                    break
        title = title.strip(" .")
        if len(title) > 90:
            details = (title + " " + details).strip()
            title = title[:87].rsplit(" ", 1)[0] + "…"
        if title:
            step = {"title": title, "details": details.strip(), "n": len(out) + 1}
            if after is not None:
                step["after"] = after
            if covers:
                step["covers"] = covers
            out.append(step)
    for step in out:
        step.pop("n", None)
    # More than fit: the last one takes on the rest, so none of the work is lost.
    for extra in out[max_steps:]:
        last = out[max_steps - 1]
        last["details"] = f"{last['details']} Then: {extra['title']}. {extra['details']}".strip()
        if covers := sorted({*last.get("covers", []), *extra.get("covers", [])}):
            last["covers"] = covers
    return out[:max_steps]


_DONE_WHEN = re.compile(r"\b(?:done|finished|complete)\s*(?:when|if|once|means|looks like|:)", re.I)


def review(text: str, max_steps: int | None = None) -> str:
    """What's wrong with the planner's plan, to send back with it, or "". Only what code can
    tell for certain: points of the request that no step covers, steps that don't say when
    they're done, and too many of them."""
    max_steps = max_steps or settings.plan_max_steps
    text = _clean(text).strip()
    steps = _steps(text, 99)
    if not steps:  # DIRECT: there's no plan to judge
        return ""
    wrong = []
    if vague := [str(i) for i, s in enumerate(steps, 1) if not _DONE_WHEN.search(s["details"])]:
        wrong.append(f"- No \"Done when:\" in step{'' if len(vague) == 1 else 's'} {', '.join(vague)}. Say what one "
                     "check shows it's done. If it takes several, it's several steps.")
    asks, covered = _asks(text), {c for s in steps for c in s.get("covers", [])}
    if not asks:
        wrong.append("- No ASKS list. List everything the user asked for, how it should look or read included, and end "
                     "each step with the points it covers.")
    elif missed := [a for a in asks if a["id"] not in covered]:
        wrong.append("- No step covers " + "; ".join(f"{a['id']} ({_clip(a['text'], 120)})" for a in missed)
                     + ". Add it to a step whose check would show it isn't met, or add a step for it.")
    if len(steps) > max_steps:
        wrong.append(f"- {len(steps)} steps, and at most {max_steps} fit. Put the most closely related ones together.")
    if not wrong:
        return ""
    return (f"\n\nYou answered:\n{_clip(text, 6000)}\n\nFix this first:\n" + "\n".join(wrong)
            + "\nReply with the whole plan again, in the format above, with every step.")


def parse_split(text: str) -> list[dict] | None:
    """The smaller steps a step is split into, or None: it stays whole (or it can't be read)."""
    text = _clean(text).strip()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if re.match(r"^\W*whole\b", first, re.I):
        return None
    return _steps(text, MAX_PIECES) or None


def parse(text: str, max_steps: int | None = None) -> dict | None:
    """The planner's answer: {brief, steps} with at least two steps, or None (DIRECT, or
    nothing usable, which is treated the same: the request runs as one run)."""
    max_steps = max_steps or settings.plan_max_steps
    text = _clean(text).strip()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if re.match(r"^\W*direct\b", first, re.I):
        return None
    brief = ""
    m = re.search(r"^\s*BRIEF\s*:\s*(.+)$", text, re.M | re.I)
    if m:
        brief = m.group(1).strip()
    steps = _steps(text, max_steps)
    if len(steps) < 2:
        return None
    return {"brief": brief, "steps": steps, "asks": _asks(text)}


_PLAN_SAYS = re.compile(r"PLAN:\W*(.*)")
_NO_CHANGE = re.compile(r"(?:is |remains |stays )?(?:un-?changed|no changes?|not changed|no updates?|none|"
                        r"(?:the )?same|as planned|on track|keep|still (?:fits|holds|valid|stands|good))\b", re.I)


def asks_for_change(result: str) -> bool:
    """Whether a step's result asks for a different plan: a "PLAN:" line that says more than
    that it's unchanged, which small models like to report (seen 2026-12-15)."""
    for m in _PLAN_SAYS.finditer(result):
        said = m.group(1)
        if not _NO_CHANGE.match(said) or re.search(r"\b(?:but|except|however)\b", said, re.I):
            return True
    return False


def parse_revision(text: str, max_steps: int | None = None) -> dict:
    """{"keep": True} | {"stop": why} | {"steps": [...], "brief": new brief or ""}. Anything unreadable keeps the plan."""
    max_steps = max_steps or settings.plan_max_steps
    text = _clean(text).strip()
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if re.match(r"^\W*stop\b", first, re.I):
        return {"stop": re.sub(r"^\W*stop\b[\s:.-]*", "", first, flags=re.I).strip() or "no reason given"}
    steps = _steps(text, max_steps)
    if steps and not re.match(r"^\W*keep\b", first, re.I):
        m = re.search(r"^\s*BRIEF\s*:\s*(.+)$", text, re.M | re.I)
        return {"steps": steps, "brief": m.group(1).strip() if m else ""}
    return {"keep": True}


# --------------------------------------------------------------------------- prompts

def _clip(text: str, n: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= n else text[:n].rstrip() + "…"


def conversation_brief(history: list | None, *, turns: int = 6, clip: int = 600) -> str:
    """The last few things said in the conversation, for the planner."""
    from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

    lines: list[str] = []
    for m in history or []:
        if isinstance(m, ModelRequest):
            for p in m.parts:
                if isinstance(p, UserPromptPart):
                    c = p.content if isinstance(p.content, str) else " ".join(
                        x for x in p.content if isinstance(x, str))
                    lines.append(f"User: {_clip(c, clip)}")
        elif isinstance(m, ModelResponse):
            text = " ".join(p.content for p in m.parts if isinstance(p, TextPart)).strip()
            if text:
                lines.append(f"Agent: {_clip(text, clip)}")
    return "\n".join(lines[-turns:])


def planner_prompt(prompt: str, *, about: str, recent: str) -> str:
    parts = [about] if about else []
    if recent:
        parts.append("The conversation so far (latest last):\n" + recent)
    parts.append("The request:\n" + _clip(prompt, 6000))
    return "\n\n".join(parts)


def _plan_lines(plan: dict, current: int | None = None, *, results: bool = True) -> str:
    rows = []
    for s in plan["steps"]:
        tag = "now" if s["n"] == current else {"pending": "to do"}.get(s["status"], s["status"])
        if s["status"] == "pending" and "cut" in s:
            tag = "interrupted"
        row = f"{s['n']}. [{tag}] {s['title']}"
        if results and s.get("summary") and s["status"] in FINISHED:
            row += f"\n   Result: {_clip(s['summary'], 600)}"
        rows.append(row)
    return "\n".join(rows)


def messages_text(plan: dict) -> str:
    """What you said while the agent worked on this plan, for its steps and its reply."""
    said = plan.get("messages") or []
    if not said:
        return ""
    return ("\n\nWhile you worked on this, the user added (where it differs from the request, "
            "it wins):\n" + "\n\n".join(_clip(m["text"], 3000) for m in said))


STEP_HEAD = "[Next actions: step "
FINAL_MARK = "\n\n[You worked through this request as next actions. Results:\n"


def uncovered(plan: dict) -> list[dict]:
    """Points of the request that none of the plan's steps covers, as it stands: replanning
    can lose one. Nothing when its steps don't say what they cover."""
    steps = active(plan)
    if not any(s.get("covers") for s in steps):
        return []
    has = {c for s in steps if s["status"] not in ("skipped", "stopped", "failed") for c in s.get("covers") or []}
    return [a for a in plan.get("asks") or [] if a["id"] not in has]


def _asked(plan: dict) -> str:
    return "\n".join(f"{a['id']}. {a['text']}" for a in plan.get("asks") or [])


def step_prompt(plan: dict, step: dict, request: str) -> str:
    wanted = set(needs(step))
    done = [s for s in plan["steps"] if s["status"] in FINISHED and s["n"] in wanted and s.get("details")]
    carried = "".join(f"\n\nWhat step {s['n']} left for the next steps:\n"
                      f"{_clip(s['details'], CLIP_FOUND if s.get('split') else CLIP_RESULT)}"
                      for s in done)
    mine = [a["text"] for a in plan.get("asks") or [] if a["id"] in (step.get("covers") or [])]
    meets = ("\n\n[What the user asked for that this step has to meet: " + "; ".join(mine)
             + ". Judge your work by that too, not only by the check.]") if mine else ""
    again = ""
    if step.get("restarts"):
        again = ("\n\n[This step was started before and interrupted (a worker restart, a tool "
                 "server that couldn't be reached, or a message from the user). Files and notes from that attempt may already "
                 "be there: check your workbench and read_notes, keep what's done and finish the rest.]")
    return (f"{STEP_HEAD}{step['n']} of {len(plan['steps'])}]\n"
            f"Request: {plan.get('brief') or _clip(request, 1500)}\n\n"
            f"The user's message:\n{_clip(request, 3000)}{messages_text(plan)}\n\n"
            f"Plan:\n{_plan_lines(plan, step['n'])}{carried}\n\n"
            f"Your step now: {step['n']}. {step['title']}\n{step.get('details') or ''}".rstrip() + meets + again)


# Where a delegated task's pointer to its agent's earlier scratch pads starts (Runtime.
# _earlier_pads): recall never matches on it, as talk of notes would match notes-themed memories.
EARLIER_PADS_MARK = "\n\n[Your notes from earlier tasks in this conversation"


# Where the last run's reply starts in a scheduled run's prompt (scheduler._last_reply). Recall
# never matches on it: it would bring back what that report was about, not what's asked now.
LAST_RUN_MARK = "\n\n<last-run-reply>\n"


def recall_text(prompt: str) -> str:
    """What memory, the library and skills are matched against: the request itself, not the
    plan and the step results wrapped around it. For a step, the request and that step's own
    task; for the final reply, the user's message. Anything else is returned as it is, less
    any pointer to earlier scratch pads (EARLIER_PADS_MARK) and a schedule's last reply
    (LAST_RUN_MARK)."""
    prompt = prompt.split(EARLIER_PADS_MARK, 1)[0]
    if prompt.startswith(STEP_HEAD):
        req = prompt.split("\nRequest: ", 1)[-1].split("\n\nThe user's message:", 1)[0]
        task = prompt.rsplit("\nYour step now: ", 1)[-1]
        for added in ("\n\n[What the user asked for", "\n\n[This step was started"):
            task = task.split(added, 1)[0]
        req = req.split(LAST_RUN_MARK, 1)[0]
        return f"{req.strip()}\n{task.strip()}".strip() or prompt
    if FINAL_MARK in prompt:
        prompt = prompt.split(FINAL_MARK, 1)[0].strip() or prompt
    return prompt.split(LAST_RUN_MARK, 1)[0]


def _remaining(plan: dict) -> str:
    """The steps still to do, whole: what a replacement for them has to cover."""
    rows = [f"{s['n']}. {s['title']} | {s.get('details') or ''}".rstrip(" |")
            for s in plan["steps"] if s["status"] == "pending"]
    return "\n\nThe remaining steps in full:\n" + ("\n".join(rows) or "(none left)")


def _keep_covered(plan: dict) -> str:
    """For a replan: the points of the request, which the new steps still have to cover."""
    if not plan.get("asks"):
        return ""
    return (f"\n\nWhat the user asked for:\n{_asked(plan)}\nThe plan still has to cover every point. End each new "
            "step with the ones it covers: | covers: a, b")


def revise_prompt(plan: dict, step: dict) -> str:
    return (f"Request: {plan.get('brief')}{_keep_covered(plan)}\n\nPlan:\n{_plan_lines(plan)}{_remaining(plan)}\n\n"
            f"Step {step['n']} ({step['title']}) just finished: {step['status']}.\n"
            f"{_clip(step.get('summary') or '', 800)}\n{_clip(step.get('details') or '', 800)}").strip()


def split_prompt(plan: dict, step: dict, *, did: str, found: str) -> str:
    """For SPLIT_RULES: the plan, the step, and what its run did and found out."""
    return (f"Request: {plan.get('brief')}{_keep_covered(plan)}\n\nPlan:\n{_plan_lines(plan)}{_remaining(plan)}\n\n"
            f"The step it's on: {step['n']}. {step['title']} | {step.get('details') or ''}\n\n"
            f"What it did on it:\n{did}\n\nWhat it wrote down about it:\n{_clip(found, CLIP_FOUND)}").strip()


def message_prompt(plan: dict, messages: list[dict], batch: list[dict], request: str = "") -> str:
    """For MESSAGE_RULES: the plan, how the steps that just ran went, and the new messages."""
    ran = "".join(f"\n\nStep {s['n']} ({s['title']}) just finished: {s['status']}.\n"
                  f"{_clip(s.get('summary') or '', 800)}\n{_clip(s.get('details') or '', 800)}".rstrip()
                  for s in batch)
    ran += "".join(
        f"\n\nStep {s['n']} ({s['title']}) was interrupted by the message. What it had done:\n{_clip(s['cut'], 1500)}\n"
        f"With KEEP it carries on from there. If it still stands but other steps change, put it in "
        f"your list as: CONTINUE {s['n']}\nIt then carries on from where it was too, with everything it "
        f"has found and made; only if it should do something more as well, write: CONTINUE {s['n']} | "
        "<what to add>. Write a new step in its place only if it should go another way, and say "
        "there what to use of what it had done."
        for s in plan["steps"] if s["status"] == "pending" and "cut" in s)
    earlier = [m for m in plan.get("messages") or [] if m not in messages]
    before = ("\n\nThe user had already added:\n" + "\n\n".join(_clip(m["text"], 1000) for m in earlier)
              if earlier else "")
    asked = f"\n\n{'The task as it was given' if plan.get('kind') == 'task' else 'The user' + chr(39) + 's original message'}:\n{_clip(request, 3000)}" if request else ""
    return (f"Request: {plan.get('brief')}{asked}{_keep_covered(plan)}\n\nPlan:\n{_plan_lines(plan)}{_remaining(plan)}"
            f"{ran}{before}\n\n"
            "The user's new message:\n" + "\n\n".join(_clip(m["text"], 3000) for m in messages))


def _source_key(src: dict) -> str:
    return (src.get("url") or "").strip().rstrip("/").lower()


def merge_sources(into: list[dict], new) -> list[dict]:
    """Add `new` sources (dicts or Source models) to `into`, one per URL: a source already
    there keeps its fields and gets any it was missing. Returns `into`."""
    seen = {_source_key(x): x for x in into}
    for src in new or []:
        src = src.model_dump() if hasattr(src, "model_dump") else dict(src)
        key = _source_key(src)
        if not key:
            continue
        if key in seen:
            for k, v in src.items():
                if v and not seen[key].get(k):
                    seen[key][k] = v
            continue
        into.append(src)
        seen[key] = src
    return into


def plan_sources(plan: dict) -> list[dict]:
    """Every source the plan's steps reported, in step order, one per URL."""
    out: list[dict] = []
    for s in plan.get("steps", []):
        merge_sources(out, s.get("sources"))
    return out


def source_lines(sources: list[dict], limit: int | None = None) -> str:
    """Sources as a Markdown list, in full: URL, title, displayed date, what it supports."""
    rows = []
    for src in sources[:limit] if limit else sources:
        row = f"- {src.get('url', '').strip()}"
        if src.get("title"):
            row += f" — {src['title'].strip()}"
        if src.get("date_shown"):
            row += f" (shows: {src['date_shown'].strip()})"
        if src.get("supports"):
            row += f": {src['supports'].strip()}"
        rows.append(row)
    if limit and len(sources) > limit:
        rows.append(f"- …and {len(sources) - limit} more, kept with the plan")
    return "\n".join(rows)


def final_room(window: int) -> int:
    """Characters of step results and notes to put in the final prompt, for this window."""
    return max(6000, min(48_000, int(window * 3.5 * 0.3)))


def final_prompt(request: str, plan: dict, *, worker: bool, files: list[str] | None = None,
                 notes: str = "", room: int = 24_000) -> str:
    """`notes`: the job's scratch pad. It's put in, not left to be asked for: told only that it
    was there, an agent wrote its reply without opening it, from results cut to 900 characters,
    and turned a figure in its notes around (2026-12-22)."""
    notes = notes.strip()
    # The results get what the notes leave, at least half.
    each = max(900, (room - min(len(notes), room // 2)) // max(1, len(plan["steps"])))
    rows = []
    for s in plan["steps"]:
        row = f"{s['n']}. [{s['status']}] {s['title']}"
        summary = _clip(s.get("summary") or "", each)
        if summary:
            row += f": {summary}"
        if s.get("details"):
            row += f"\n   {_clip(s['details'], max(300, each - len(summary)))}"
        rows.append(row)
    why = f"\nThe plan stopped early: {plan['stopped_because']}" if plan.get("stopped_because") else ""
    sources = plan_sources(plan)
    if sources:
        why += ("\nSources the steps opened (in full; use these instead of looking them up "
                "again" + (", and put the ones your result rests on in its sources" if worker
                           else ", and link the ones your reply rests on") + "):\n"
                + source_lines(sources, MAX_SOURCES))
    more = opened.unlisted(plan.get("opened") or [], sources)
    if more:
        why += ("\nPages the steps opened without listing them as sources. If one of your findings "
                "came from one, " + ("put it in your sources with what it supports" if worker
                                     else "link it") + "; leave out the rest:\n"
                + source_lines([{**x, "supports": ""} for x in more]))
    if plan.get("asks"):
        why += (f"\nWhat was asked for, point by point:\n{_asked(plan)}\nGo through it before you write. Say plainly "
                "which points aren't met, and which nobody has checked in real use; don't call something checked "
                "when a step's result doesn't say how.")
        if missed := uncovered(plan):
            why += " No finished step covers: " + "; ".join(a["text"] for a in missed) + "."
    if notes:
        shown = _clip(notes, room // 2)
        why += (f"\nYour notes from the steps{' (the rest: read_notes)' if len(notes) > len(shown) else ''}:\n{shown}"
                "\nWrite from the results and these notes, and check each claim against them, the opening summary "
                "too: who said or did what, which way a figure goes, its date, and what's confirmed or only claimed.")
    to = ("Return your WorkResult to whoever delegated this" if worker
          else "Write your reply to the user")
    if files:
        why += ("\nFiles already attached during the steps (they go with your reply): "
                + "; ".join(files) + ". Don't send them again unless you changed them.")
    why += ("\nSend each finished file once. Sending a file again with the same name, or "
            "another archive of the same thing (a .zip after a .tar.gz), replaces the earlier one. "
            "Use the names the tool results give: a file may be renamed or packed into a zip.")
    return (f"{request}{messages_text(plan)}{FINAL_MARK}"
            + "\n".join(rows) + why +
            f"\n{to} now, from these results. "
            "Don't redo the work: use tools only to check or fix something small, or to send "
            "the files the steps made that the reply should include. If a step failed or was "
            "skipped, say what's missing.]")


# --------------------------------------------------------------------------- plans

def new_plan(*, job, agent, draft: dict, depth: int) -> dict:
    now = _now()
    return {
        "job_id": job.id, "thread_id": job.origin_thread_id, "agent_id": agent.id,
        "agent": agent.name, "parent_job_id": job.parent_job_id, "depth": depth,
        "kind": getattr(job.kind, "value", job.kind),
        "brief": draft.get("brief") or "", "asks": draft.get("asks") or [], "status": "working", "revisions": 0,
        "stopped_because": "", "created_at": now, "updated_at": now,
        "steps": [{"n": i, "title": s["title"], "details": s.get("details", ""),
                   "status": "pending", "summary": "", "started_at": None, "finished_at": None,
                   **({"after": s["after"]} if s.get("after") is not None else {}),
                   **({"covers": s["covers"]} if s.get("covers") else {})}
                  for i, s in enumerate(draft["steps"], 1)],
    }


def interrupt(plan: dict) -> None:
    """The worker is going away mid-plan: leave the plan to be resumed."""
    for s in plan["steps"]:
        if s["status"] == "running":
            s["status"] = "pending"
            s["restarts"] = s.get("restarts", 0) + 1
    if plan["status"] != "writing":
        plan["status"] = "interrupted"
    plan["interrupted"] = plan.get("interrupted", 0) + 1


def resume(plan: dict) -> None:
    """A job picked up again: carry on from the first step that hasn't finished. A step
    left running (the worker died without a word) runs again."""
    for s in plan["steps"]:
        if s["status"] == "running":
            s["status"] = "pending"
            s["restarts"] = s.get("restarts", 0) + 1
    if plan["status"] in ("working", "interrupted"):
        plan["status"] = "working"
    elif plan["status"] in ("done", "partial", "failed"):
        plan["status"] = "writing"  # the steps finished; the reply never got sent
    plan["resumed"] = plan.get("resumed", 0) + 1


def next_step(plan: dict) -> dict | None:
    return next((s for s in plan["steps"] if s["status"] == "pending"), None)


def needs(step: dict) -> list[int]:
    """The earlier steps this one waits for: those its `after` names, else the one before."""
    after = step.get("after")
    return [step["n"] - 1] if after is None else list(after)


def ready_steps(plan: dict, width: int) -> list[dict]:
    """Pending steps whose earlier steps have finished, in order, at most `width`. The
    first pending step is always ready (it can only wait for finished ones), so a plan
    never stalls; with width 1 this is the next step, as when steps all ran in turn."""
    by_n = {s["n"]: s for s in plan["steps"]}
    out: list[dict] = []
    for s in plan["steps"]:
        if s["status"] != "pending":
            continue
        if all(by_n[k]["status"] in FINISHED for k in needs(s) if k in by_n and k < s["n"]):
            out.append(s)
            if len(out) >= max(1, width):
                break
    return out


def active(plan: dict) -> list[dict]:
    """The plan's steps, without the ones that were replaced: what "3 next actions" counts."""
    return [s for s in plan["steps"] if s["status"] != "replaced"]


def change_note(agent: str, plan: dict, why: str, *, replaced: int = 0) -> str:
    """What the chat says when a plan's remaining steps change."""
    n, left = len(active(plan)), sum(1 for s in plan["steps"] if s["status"] == "pending")
    note = f"{agent} adjusted the plan {why}: now {n} next action{'' if n == 1 else 's'}, {left} still to do."
    if replaced:
        note += (" The interrupted one was replaced." if replaced == 1
                 else f" The {replaced} interrupted ones were replaced.")
    return note


_CONTINUE = re.compile(r"^continue\b\W*(?:(?:step\s*)?(\d+)\b|$)", re.I)


def resolve(plan: dict, steps: list[dict]) -> list[dict]:
    """The planner's new list with each "CONTINUE <n>" turned into the remaining step it
    names ("goes_on": that step, "extra": what it should do as well). One that names a step
    that isn't waiting is dropped, and the `after` numbers follow."""
    pending = {s["n"]: s for s in plan["steps"] if s["status"] == "pending"}
    cut = [n for n, s in pending.items() if "cut" in s]
    out: list[dict] = []
    place: dict[int, int] = {}  # position in the planner's list -> in ours
    for i, s in enumerate(steps, 1):
        m = _CONTINUE.match(s["title"])
        if m:
            # Without a number it can only mean the interrupted step, if there's just one.
            n = int(m.group(1)) if m.group(1) else cut[0] if len(cut) == 1 else 0
            old = pending.pop(n, None)
            if old is None:
                continue
            extra = (s.get("details") or "").strip()
            # It may name the step again, or repeat it, rather than only say what to add.
            extra = re.sub(rf"^{re.escape(old['title'])}(?:\W+|$)", "", extra, flags=re.I)
            if extra == (old.get("details") or "").strip():
                extra = ""
            s = {"goes_on": old, "extra": extra, "after": s.get("after")}
        if s.get("after"):
            s = {**s, "after": [place[k] for k in s["after"] if k in place]}
        out.append(s)
        place[i] = len(out)
    return out


def replace_remaining(plan: dict, steps: list[dict], *, asked: bool = False) -> None:
    """New remaining steps. `asked`: because of a message from you, which doesn't use up the
    plan's revisions, and gets a full plan's worth of steps however many are done."""
    steps = [s if "goes_on" in s else dict(s) for s in steps]
    kept = [s for s in plan["steps"] if s["status"] != "pending"]
    for i, s in enumerate(kept, 1):  # steps run side by side can leave a gap where one was replaced
        s["n"] = i
    # Steps that came from splitting one don't use up the plan's room, and a step that failed
    # may be replaced by two without the last one falling off a full plan.
    waiting = len(plan["steps"]) - len(kept)
    room = settings.plan_max_steps if asked else max(
        waiting + 2, settings.plan_max_steps - len(kept) + plan.get("split_steps", 0))
    base = len(kept)
    # What a step that waits for nothing new still gets the details of: the last finished step,
    # as any next step does, and the interrupted ones it takes over from.
    before = sorted({base, *(s["n"] for s in kept if s["status"] == "replaced")}) if base else []
    for i, s in enumerate(steps[:room], 1):
        step = s.get("goes_on") or {
            "title": s["title"], "details": s.get("details", ""), "status": "pending", "summary": "",
            "started_at": None, "finished_at": None}
        if s.get("covers"):
            step["covers"] = s["covers"]
        step["n"] = base + i
        step.pop("after", None)  # a step that goes on: its old numbers mean nothing now
        after = s.get("after")
        if after:
            step["after"] = [base + k for k in after]
        elif after is not None or (i == 1 and len(before) > 1):
            step["after"] = before
        if s.get("extra"):
            step["details"] = f"{step.get('details') or ''}\nAlso: {s['extra']}".strip()
        kept.append(step)
    plan["steps"] = kept
    if asked:
        plan["redirected"] = plan.get("redirected", 0) + 1
    else:
        plan["revisions"] += 1


def may_split(plan: dict, step: dict) -> bool:
    """Whether a step that turns out too big may be split: not one that came from a split (it
    starts afresh instead), nor any number of them."""
    return not step.get("split_from") and plan.get("splits", 0) < MAX_SPLITS


def split_step(plan: dict, step: dict, split: Split) -> None:
    """Put the smaller steps in a step's place, right after it. It stays on the plan, as
    replaced, with what it found out, and every one of them is given that. Steps that needed
    it need all of them instead; the rest of the plan stays as it was, renumbered."""
    n, k = step["n"], len(split.steps)
    pieces = list(range(n + 1, n + k + 1))

    def moved(after: list[int]) -> list[int]:
        return sorted({y for x in after for y in (pieces if x == n else [x + k if x > n else x])})

    for s in plan["steps"]:
        if s["n"] > n:
            if s.get("after") is not None:
                s["after"] = moved(s["after"])
            elif s["n"] == n + 1:
                s["after"] = list(pieces)
            s["n"] += k
    base = sorted({x for x in needs(step) if x > 0} | {n})
    new = []
    for i, p in enumerate(split.steps, 1):
        own = p.get("after")
        own = [i - 1] if own is None and i > 1 else own or []
        new.append({"n": n + i, "title": p["title"], "details": p.get("details", ""), "status": "pending",
                    "summary": "", "started_at": None, "finished_at": None, "split_from": step["title"],
                    # Between them they cover what it did, unless they say which does what.
                    "covers": p.get("covers") or list(step.get("covers") or []),
                    "after": sorted({*base, *(n + x for x in own)})})
    at = next(i for i, s in enumerate(plan["steps"]) if s is step) + 1
    plan["steps"][at:at] = new
    step.update(status="replaced", split=True, finished_at=_now(), details=_clip(split.found, CLIP_FOUND),
                summary=f"Too big for one run ({split.requests} model requests): split into "
                        + (f"steps {n + 1} to {n + k}." if k > 1 else f"a smaller one, step {n + 1}."))
    plan["splits"] = plan.get("splits", 0) + 1
    plan["split_steps"] = plan.get("split_steps", 0) + k


def settle_cut(plan: dict, decision: str, going_on: list[dict] | None = None) -> int:
    """After a message that interrupted steps was weighed ("keep", "steps" or "stop"): a kept
    step goes on; otherwise one that had done something stays on the plan, with what it did,
    for the steps and the reply that follow. `going_on`: the ones new steps were put around.
    Returns how many were replaced. Call before the remaining steps are replaced."""
    replaced = 0
    for s in plan["steps"]:
        cut = s.pop("cut", None)
        stays = decision == "keep" or any(s is g for g in going_on or [])
        if cut is None or s["status"] != "pending" or stays or not s.pop("cut_work", False):
            s.pop("cut_work", None)
            continue
        s["status"] = "replaced" if decision == "steps" else "stopped"
        replaced += decision == "steps"
        s["summary"] = "Interrupted by the user's message before it finished."
        s["details"] = _clip(cut, CLIP_RESULT)
        s["finished_at"] = _now()
    return replaced


def skip_remaining(plan: dict, status: str = "skipped") -> None:
    for s in plan["steps"]:
        if s["status"] in ("pending", "running"):
            s["status"] = status


def outcome(plan: dict) -> str:
    st = [s["status"] for s in plan["steps"] if s["status"] != "replaced"]
    if all(x == "done" for x in st):
        return "done"
    return "partial" if "done" in st else "failed"


def _key(job_id: str) -> str:
    return f"ahq:plan:{job_id}"


def _index(thread_id: str) -> str:
    return f"ahq:plans:{thread_id}"


async def save(r, plan: dict, *, ttl: int | None = None) -> None:
    plan["updated_at"] = _now()
    ttl = ttl or RUNNING_TTL
    await r.set(_key(plan["job_id"]), json.dumps(plan), ex=ttl)
    idx = _index(plan["thread_id"])
    await r.zadd(idx, {plan["job_id"]: time.time()}, nx=True)
    await r.expire(idx, max(ttl, int(await r.ttl(idx) or 0)))


async def load(r, job_id: str) -> dict | None:
    raw = await r.get(_key(job_id))
    return json.loads(raw) if raw else None


def keep(plan: dict) -> None:
    """Write a finished plan to its job row for good (Job.plan)."""
    from . import db
    from .models import Job

    with db.session() as s:
        job = s.get(Job, plan["job_id"])
        if job is None:
            return
        job.plan = dict(plan)  # reassign so the JSON column is saved
        s.add(job)
        s.commit()


def kept_for_thread(thread_id: str, limit: int = 50) -> list[dict]:
    """The conversation's finished plans from the database, the newest `limit`."""
    from sqlmodel import col, select

    from . import db
    from .models import Job

    with db.session() as s:
        rows = s.exec(select(Job.plan).where(Job.origin_thread_id == thread_id,
                                             col(Job.plan).is_not(None))
                      .order_by(col(Job.created_at).desc()).limit(limit)).all()
    return [p for p in rows if isinstance(p, dict) and p.get("job_id")]


async def live_for_thread(r, thread_id: str, limit: int = 20) -> list[dict]:
    """The conversation's plans still in Valkey, oldest first."""
    ids = await r.zrange(_index(thread_id), -limit, -1)
    out, gone = [], []
    for jid in ids:
        p = await load(r, jid)
        (out.append(p) if p else gone.append(jid))
    if gone:
        await r.zrem(_index(thread_id), *gone)
    return out


async def for_thread(r, thread_id: str, limit: int = 50) -> list[dict]:
    """The conversation's plans, oldest first: the ones in Valkey (live, or finished
    lately) over the finished ones kept in the database. Valkey's copy wins for a job in
    both."""
    plans = {p["job_id"]: p for p in kept_for_thread(thread_id, limit)}
    try:
        for p in await live_for_thread(r, thread_id):
            plans[p["job_id"]] = p
    except Exception as e:  # Valkey down: the kept plans still show
        log.warning("next actions: couldn't read live plans of %s: %s", thread_id, e)
    out = sorted(plans.values(), key=lambda p: p.get("created_at") or "")
    return out[-limit:]


def finished_ttl() -> int:
    return max(60, int(settings.pad_ttl_hours * 3600))


def plan_level(agent) -> str:
    """How hard the agent reasons when planning and revising: its plan_thinking, else high."""
    return getattr(agent, "plan_thinking", None) or PLAN_THINKING


def harder_retry_level(agent) -> str | None:
    """The level to retry a step that didn't finish at: the planning level, when the agent's
    steps run lower on the scale. None when they don't (or the levels aren't comparable)."""
    step, plan = (agent.thinking or "").lower(), plan_level(agent).lower()
    if step in ORDER and plan in ORDER and ORDER.index(plan) > ORDER.index(step):
        return plan
    return None


HARDER_NOTE = (
    "\n\n[An earlier attempt at this step ended {status}: {summary} You now have more room to "
    "reason. Check what that attempt already changed (read the files, run the tests), work out "
    "why it didn't finish, then finish the step.]")
