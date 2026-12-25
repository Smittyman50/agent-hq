"""Taking stock: a run that isn't getting anywhere stops, sums up and starts fresh, on the
same model, before any fallback is asked.

Seen 2026-12-16: an agent on a local model spent 250 requests looking for a bug. It read the
faulty line seven times and set it aside seven times, by reasoning, without ever testing it,
since each time its earlier conclusions had dropped out of its context. Given a short, clean
start, the same model fixed and tested the bug in two minutes.

1. **When** (Progress). Looking isn't progress: calls to read-only tools, and code run on a
   workbench (the two kinds that are also safe to cut off, app/interrupt.py). Anything else
   is: a file changed, a note taken, work delegated, a message or file sent. After
   AgentDef.fresh_start requests in a row of only looking (AHQ_FRESH_START by default, 0 =
   never), or when a run with a fallback is out of requests, it stops. At most MAX_STARTS
   times, and once for being out of requests: replayed, that run would have been stuck at
   request 90, before it had any idea of the cause, so what it found later needs a second
   look before the fallback. The last run isn't stopped for looking, only reminded (4).
2. **Sum up** (digest, RULES). The agent's own model gets a log of the run, its thoughts
   included, and lists what it knows, every explanation or approach it considered, and
   whether it tested each or only reasoned about it.
3. **Start fresh** (note). The same task again with a clean context, a full budget of
   requests, and that list: the next step it chose itself, then what was never tested. A next
   action that was too big is split into smaller ones instead, which get the list
   (nextactions.SPLIT_RULES).
4. **Remind** (Progress.reminder). Notes and saved findings are progress, but a run can go on
   finding things out for hours. An agent that can make files is told so after the same
   number of requests without making or changing one, and again each time that many pass.

Seen 2026-12-19: a coding agent spent 481 requests settling the same colours and tile numbers
before it wrote the renderer it was asked for, which then took 40. Its first summary said to
write the code next; the note left that out and sent it to the untested ideas instead. Notes
and .json dumps kept restarting the count, at 39 requests of 40.

When to stop, what goes in the log and the order of the list are code. What the model writes
in the list is up to it, so this improves its chances; it promises nothing.
"""

from __future__ import annotations

import json
import re
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelRequest, ModelResponse, TextPart, ThinkingPart, ToolCallPart, ToolReturnPart

from . import interrupt
from .config import settings

MAX_STARTS = 2          # fresh starts in one run, whatever the reasons

# Tools that only look, or prepare to, without saying so in their metadata.
# Delegating isn't one of them: handing work over gets something done.
LOOKING = (interrupt.CUTTABLE_TOOLS - {"delegate", "spawn_subagent"}) | {
    "load_tools", "load_skill", "recall", "read_notes", "read_result", "job_status", "search_knowledge", "read_document",
    "knowledge_targets", "list_attachments", "read_attachment", "list_desktop_files"}
SHARE_OF_WINDOW = 0.4   # of the context window, for the log of the run
MAX_ITEMS = 12          # of each kind in the list
ITEM_CHARS = 400


class Stuck(Exception):
    """A run made this many requests in a row without getting anything done."""

    def __init__(self, requests: int) -> None:
        super().__init__(f"{requests} model requests in a row without changing, noting or handing over anything")
        self.requests = requests


def after(agent) -> int:
    """How many requests of only looking end a run of this agent's (0 = never)."""
    own = getattr(agent, "fresh_start", None)
    return max(0, int(settings.fresh_start if own is None else own))


class Record:
    """Everything a run thought, did and saw, as it was at the time. The run's own messages
    won't do: PydanticAI keeps what the trimmer sent, so in a long run the early thoughts are
    cut short and the early tool calls gone, which is how it went round in circles."""

    def __init__(self) -> None:
        self.messages: list[ModelMessage] = []
        self._last: Any = None

    def add(self, messages: list[ModelMessage]) -> None:
        """The latest response and what came back for it, if it isn't in yet."""
        i = max((i for i, m in enumerate(messages) if isinstance(m, ModelResponse)), default=None)
        if i is None or messages[i].timestamp == self._last:
            return
        self._last = messages[i].timestamp
        self.messages += messages[i:]


class Progress:
    """Counts the requests of one run since it last got something done, and keeps its record."""

    def __init__(self, limit: int = 0, record: Record | None = None, remind: int = 0) -> None:
        self.limit = limit
        self.record = record
        self.remind = remind  # requests without making anything before a reminder (0 = never)
        self.requests = 0   # of the run so far
        self.last = 0       # when it last got something done
        self.made = 0       # when it last made something: notes and saved findings don't count
        self.reminded = 0

    def request(self, n: int, messages: list[ModelMessage] = ()) -> None:
        """Before model request n + 1. Raises Stuck when it's time to take stock."""
        self.requests = n
        if self.record is not None and n:  # before the first, the latest response is an earlier turn's
            self.record.add(messages)
        if self.limit and n - self.last >= self.limit:
            raise Stuck(n - self.last)

    def did(self, name: str, metadata: dict | None, args: dict | None = None) -> None:
        """A tool call succeeded."""
        looked = looks_only(name, metadata)
        if not looked or changes_files(args):
            self.last = self.requests
            if name not in NOTING and not (looked and only_saves_data(args)):
                self.made = self.requests

    def reminder(self) -> str:
        """What to tell the run now if it has only been finding things out, else ""."""
        since = self.requests - self.made
        if not self.remind or self.requests - max(self.made, self.reminded) < self.remind:
            return ""
        self.reminded = self.requests
        return REMINDER.format(n=since)


NOTING = {"note", "remember", "forget"}  # progress, but nothing made

REMINDER = """\
[Progress check: you've made {n} model requests without making or changing a file, apart from notes and
saved data. If this task needs something written or changed, do that in your next response, even as a
rough first version: building and testing it settles open questions faster than more looking. What's in
your notes is settled, so don't work it out again. If the work is already done, hand in your result now.
If it needs nothing written, go on only if you still lack something you can name.]"""


def looks_only(name: str, metadata: dict | None) -> bool:
    if name in LOOKING:
        return True
    md = metadata or {}
    return bool((md.get("annotations") or {}).get("readOnlyHint")) \
        or (md.get("meta") or {}).get(interrupt.META_KEY) == "ok"


# Code that changes files outside /tmp and /dev: many agents write through the shell.
_SCRATCH = re.compile(r"\d?>>?\s*(&\d|/dev/\S+|['\"]?/tmp/\S*)")
_REDIRECT = re.compile(r"""(^|[^-=<>0-9&])>>?\s*(?![\d.]+([^\w.]|$))[\w./~$"']""", re.M)
_CHANGES = re.compile(r"""\bsed\s+(-\w+\s+)*-\w*i|\btee\s|\bpatch\s"""
                      r"""|\bgit\s+(commit|apply|push|merge|checkout)\b|(^|[;&|]\s*)(mv|cp|rm)\s+(-\w+\s+)*(?!-|/tmp/)"""
                      r"""|\.write_(text|bytes)\(|\bopen\([^)]*,\s*(mode=)?['"][wax]""", re.M)


def changes_files(args: dict | None) -> bool:
    """Whether the code or command in a call looks like it changes files. A guess, and only
    ever in the run's favour: it counts as progress."""
    return any(_CHANGES.search(text) or _REDIRECT.search(shell) for text, shell in _code(args))


def _code(args: dict | None):
    """Each piece of code in a call, whole and as shell: Python in a heredoc isn't shell, and
    its `x > y` isn't a redirect."""
    for key in ("command", "code", "script"):
        text = (args or {}).get(key)
        if isinstance(text, str):
            text = _SCRATCH.sub(" ", text)
            yield text, _PY_HEREDOC.sub(r"\1 \3\n", text) if key == "command" else ""


_PY_HEREDOC = re.compile(r"""(\bpython[\d.]*\b[^\n]*)<<-?\s*['"]?(\w+)['"]?([^\n]*)\n.*?(?:^\s*\2\b|\Z)""",
                         re.M | re.S)
# Where code saves to, when it's written out: open("x", "w"), Path("x").write_text(, > x
_SAVES = re.compile(r"""\bopen\(\s*(?:['"]([^'"]+)['"]|[^,()]+)\s*,\s*(?:mode=)?['"][wax]"""
                    r"""|(?:['"]([^'"]+)['"]\s*\)|\w)\s*\.write_(?:text|bytes)\(""")
_SHELL_SAVES = re.compile(r"""(?:^|[^-=<>0-9&])>>?\s*(?![\d.]+(?:[^\w.]|$))['"]?([\w./~$-]+)""", re.M)
_OTHER_CHANGES = re.compile(r"""\bsed\s+(-\w+\s+)*-\w*i|\btee\s|\bpatch\s"""
                            r"""|\bgit\s+(commit|apply|push|merge|checkout)\b|(^|[;&|]\s*)(mv|cp|rm)\s""", re.M)
_DATA = re.compile(r"\.(json|jsonl|txt|csv|tsv|log|npy|npz|pkl|png|ppm|bin)$", re.I)


def only_saves_data(args: dict | None) -> bool:
    """Whether a call that changes files only saves what it found (a .json, a .txt). Anything
    it can't tell counts as making something."""
    saved: list[str] = []
    for text, shell in _code(args):
        if _OTHER_CHANGES.search(text):
            return False
        saved += [m.group(1) or m.group(2) or "" for m in _SAVES.finditer(text)]
        saved += [m.group(1) for m in _SHELL_SAVES.finditer(shell)]
    return bool(saved) and all(_DATA.search(p) for p in saved)


# --------------------------------------------------------------------------- the log


def _short(value: Any, n: int) -> str:
    s = value if isinstance(value, str) else json.dumps(value, default=str)
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n * 2 // 3] + " … " + s[-(n // 3):]


def digest(messages: list[ModelMessage], room: int) -> str:
    """What a run thought, did and saw, one line each, in at most about `room` characters.
    Thoughts are kept longest: what was concluded, and how, is in them and nowhere else."""
    thought, seen = 900, 240
    while True:
        lines: list[tuple[bool, str]] = []
        for m in messages:
            for p in m.parts:
                if isinstance(p, ThinkingPart) and p.content.strip():
                    lines.append((True, "THOUGHT: " + _short(p.content, thought)))
                elif isinstance(p, TextPart) and p.content.strip():
                    lines.append((True, "SAID: " + _short(p.content, thought)))
                elif isinstance(p, ToolCallPart):
                    lines.append((False, f"DID: {p.tool_name} {_short(p.args or {}, 160)}"))
                elif isinstance(p, ToolReturnPart) and seen:
                    lines.append((False, "SAW: " + _short(p.content, seen)))
        size = sum(len(t) + 1 for _, t in lines)
        if size <= room:
            return "\n".join(t for _, t in lines)
        if seen:
            seen = seen // 2 if seen > 60 else 0
            continue
        if thought > 300:
            thought = 300
            continue
        # Still too long: the middle goes, what it did before what it thought.
        keep = [True] * len(lines)
        order = sorted(range(len(lines)), key=lambda i: (lines[i][0], abs(i - len(lines) * 0.4)))
        for i in order:
            if size <= room - 60:
                break
            keep[i], size = False, size - len(lines[i][1]) - 1
        return "\n".join(t for (_, t), k in zip(lines, keep) if k) + "\n(parts of a long log are left out)"


# --------------------------------------------------------------------------- the list

RULES = """\
You are {name}, an AI agent, looking back over your own work. You've made {n} model requests on
the task below {why}. You'll start on it fresh, without this log, so write down what your
next attempt needs. Be honest about what was tested. "Tested" means you ran something, or
looked something up, whose result could have shown it to be wrong. Reading code or text and
concluding "this looks fine" or "this can't be it" is REASONED, however sure you were.

Long thoughts, calls and results are cut short in this log (" … ") to make it fit. You saw them
in full at the time, so a cut here doesn't mean you never read something.

Reply in exactly this format and nothing else, one line each, without repeating yourself:
FACT: <something you established, with the file and line, command or source it rests on>
IDEA: <a possible cause, answer or approach> | TESTED | <how, and what came out>
IDEA: <a possible cause, answer or approach> | REASONED | <why you set it aside>
IDEA: <a possible cause, answer or approach> | OPEN | <what would settle it>
NEXT: <the one thing to do first. If the task is to make or change something and the log shows it isn't
written yet, that's writing it. If it's to find a cause, the test that could settle the likeliest one>

List every idea that comes up in the log, above all ones you came back to more than once."""

_LINE = re.compile(r"^\W*(FACT|IDEA|NEXT)\W*:\s*(.+)$", re.I)


def parse(text: str) -> dict[str, list]:
    """{"facts": [...], "untested": [(idea, why)], "tested": [(idea, how)], "next": [...]}"""
    out: dict[str, list] = {"facts": [], "untested": [], "tested": [], "next": []}
    seen: set[str] = set()
    for line in (text or "").splitlines():
        m = _LINE.match(line.strip())
        if not m:
            continue
        kind, rest = m.group(1).upper(), m.group(2).strip().strip("*").strip()
        key = re.sub(r"\W+", " ", rest.split("|")[0].lower()).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        if kind == "IDEA":
            idea, state, *why = [x.strip() for x in rest.split("|", 2)] + [""] * 2
            into = "tested" if re.match(r"\W*tested\b", state, re.I) else "untested"
            out[into].append((idea[:ITEM_CHARS], why[0][:ITEM_CHARS]))
        else:
            out["facts" if kind == "FACT" else "next"].append(rest[:ITEM_CHARS])
    return {k: v[:MAX_ITEMS] for k, v in out.items()}


def why(stuck: Stuck | None) -> str:
    return (f"and the last {stuck.requests} changed nothing" if stuck is not None
            else "and used up this run's limit before finishing")


def findings(said: str) -> str:
    """The model's list in order: what's established, what isn't tested, what is."""
    found = parse(said)

    def block(title: str, rows: list) -> str:
        if not rows:
            return ""
        text = [f"{i}. {r}" if isinstance(r, str) else f"{i}. {r[0]}" + (f" ({r[1]})" if r[1] else "")
                for i, r in enumerate(rows, 1)]
        return f"\n\n{title}\n" + "\n".join(text)

    if not any(found.values()):
        return f"\n\nWhat you wrote down about it:\n{said.strip()[:4000]}" if said.strip() else ""
    return (block("What you established:", found["facts"])
            + block("NOT TESTED. You came across these and never put them to a test, even where you decided "
                    "against them:", found["untested"])
            + block("Tested and settled, so leave these:", found["tested"]))


def note(requests: int, reason: str, did: str, said: str) -> str:
    """What the fresh start is told, after the task itself. `did`: what the run did (see
    runtime.handover_brief). `said`: the model's list, "" when it couldn't be had."""
    found = parse(said)
    out = (f"[You already made {requests} model requests on this {reason}. You're starting fresh, without that "
           f"long transcript. Files you wrote and notes you took are still there.\n\nWhat you did:\n{did}")
    out += findings(said)
    if found["next"]:
        out += f"\n\nStart with the next step you chose yourself: {found['next'][0]}"
    if found["untested"]:
        first = ("Then take the untested ones your work depends on, and leave the rest." if found["next"]
                 else "Start with the untested ones.")
        out += (f"\n\n{first} For each, do the smallest thing whose result could prove it "
                "right or wrong (run a few lines, print the value, look up the figure), and believe the result "
                "over your reasoning: being sure is how they were missed. Only then look further.")
    if found["facts"]:
        out += "\n\nWhat you established is settled: use it, don't work it out again."
    return out + ("\n\nUse `note` for each thing you settle. Once the task is done and tested, hand it in: "
                  "checking again what already works uses up this run. If you don't get there, say what "
                  "you tested and what's still open.]")
