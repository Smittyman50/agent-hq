"""Does a reply say what the agent actually found?

Seen 2026-12-22: a researcher's three steps read ten good pages, and its reply got two things
wrong that its own notes and pages had right. It said a figure was "80% below" when the person
quoted had said 80% restored, and it opened with "no direct strike in the past two days" when
a page it had read reported that an official said there had been one. Agents were told to write
from their notes; nothing checked that they had.

So before a reply goes out, for every agent and whatever it read (web pages, search results,
command output, files, a delegate's result), one short request compares the draft with the
agent's notes and with what its tools returned (RULES). The model only proposes; code decides:

* A claim said to be WRONG counts only when the reply really says it and the words quoted
  against it really are in what was read, or in the notes. The notes are the agent's own and can
  be what's wrong, so one that only a note backs goes back with the closest passage beside it.
* A claim said to be UNSUPPORTED counts only when it holds a figure or a name that appears
  nowhere in what was read, the notes or the conversation.
* A weekday that doesn't belong to its date ("Sunday Dec 21") is found by code alone, in the
  reply and as each note is taken (weekdays).

What's left goes back to the agent once, with the quotes, to fix or to keep with a reason
(nudge, sent by the output validator in app/runtime.py). A reply that rests on web pages and
links none of them is told so at the same time; that needs no model.

It costs one request, on the agent's own model. Nothing is checked when there's nothing to
check against: no tool results and no notes, or a reply of a line or two. Test runs aren't
checked. If the check itself fails or takes too long, the reply goes out as it is.

It may write MOST_TOKENS, thinking included. Seen 2026-12-27: a weather report's check, usually a
matter of 3 seconds, thought for 4,000 tokens on qwen4 and held up a spoken answer for 18. Basalt
gives thinking three quarters of the limit and then has the model answer. A server that just cuts
it off leaves no answer: then it's asked once more without thinking, which takes about a second.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import date
from typing import Any

from . import opened

MIN_REPLY = 200         # characters: a shorter reply isn't worth a request
MIN_READ = 200          # characters read, below which there's nothing to compare with
MAX_KEPT = 400_000      # characters of tool results kept for one job
MAX_ONE = 40_000        # of one tool result
MAX_NOTES = 14_000      # of notes shown to the check
MAX_SHOWN = 36_000      # characters of what was read shown to the check, at most
MIN_SHOWN = 6_000
WINDOW_SHARE = 0.35     # and at most this much of the model's context window
PASSAGE = 600           # characters, roughly, in one passage
PER_CLAIM = 6           # passages picked for each claim, at most
POINTERS = 4            # and pointed to beside it
MAX_FINDINGS = 8
TIMEOUT = 120           # seconds for the check
MOST_TOKENS = 2000      # one check may write, thinking included: found the same errors as without a limit
LEVEL = "low"           # how hard it reasons: medium took longer on the reply above and found no more

# Agent HQ's own bookkeeping: nothing in these results is a finding. Notes come in separately.
_NOT_EVIDENCE = re.compile(r"^(?:note|read_notes|remember|forget|confirm|load_tools|send_\w+|propose_\w+|suggest_\w+|"
                           r"add_action|start_action|finish_action|ask_\w+|request_\w+|escalate|stop_job)$")

RULES = """\
You check a draft reply against what its writer actually read, before the reply is sent. You
get the request, the writer's notes, passages from what was read (each with its source), and
the draft. Go through the draft's claims one by one, the opening summary first: it's often
broader than the evidence under it.

Compare the draft with the notes first: wherever they differ (who said it, up or down, how much,
when), find the passage that settles it. The passages are the evidence; the notes are the writer's
own and can be mistaken, so a note alone doesn't make a claim wrong. For each "X said" in the
draft, find the passage with X's own words, and check that a figure next to a name is that person's
and not the article's or someone else's.

Report a claim as WRONG when the passages say otherwise, such as:
- the opposite direction or a different figure, date, name or place;
- words or acts given to the wrong person or source;
- "none", "no new" or "not confirmed" when a passage reports one, even if only by an unnamed
  official or one side;
- a claim by one side told as fact, or something old told as new.
Report a claim as UNSUPPORTED when it gives a specific figure, name, quote or event that is in
neither the notes nor the passages. You see passages, not everything, so only do this for
something the notes or passages would have to mention.

Don't report wording, style, order, rounding, or things left out that change nothing, or
what the draft already explains correctly. Calling a figure doubtful doesn't excuse giving it to
the wrong person. Most drafts have few errors or none.

Answer OK (that one word) when there's nothing to report. Otherwise one line for each problem,
at most 8, the most serious first, in exactly this format and nothing else:
WRONG | <the claim, copied exactly from the draft> | <what's wrong, in one sentence> | <the words that show it, copied exactly from the passages, or from the notes when no passage has it>
UNSUPPORTED | <the claim, copied exactly from the draft> | <what isn't in what was read>"""


# --------------------------------------------------------------------------- what was read


def _flat(value: Any, depth: int = 0) -> str:
    """A tool's result as text: a page's text as it is, a list one item per line."""
    if isinstance(value, str):
        if depth == 0 and value.lstrip()[:1] in "{[":
            try:
                return _flat(json.loads(value), 1)
            except ValueError:
                pass
        return value
    if isinstance(value, dict):
        long = {k: v for k, v in value.items() if isinstance(v, (dict, list)) or isinstance(v, str) and len(v) > 300}
        short = " · ".join(f"{k}: {v}" for k, v in value.items() if k not in long and v not in (None, "", []))
        return "\n".join(x for x in (short, *(_flat(v, depth + 1) for v in long.values())) if x)
    if isinstance(value, (list, tuple)):
        return "\n".join(_flat(v, depth + 1) for v in value)
    if hasattr(value, "model_dump"):
        return _flat(value.model_dump(mode="json"), depth + 1)
    if hasattr(value, "return_value"):
        return _flat(value.return_value, depth + 1)
    return "" if value is None or isinstance(value, bytes) else str(getattr(value, "text", value))


def keep(into: list[dict], tool: str, args: dict | None, result: Any) -> None:
    """Remember what a tool call returned, for the check. Never the same text twice."""
    if _NOT_EVIDENCE.match(tool):
        return
    text = _flat(result).strip()[:MAX_ONE]
    if not text or any(text == e["text"] for e in into):
        return
    page = opened.from_call(tool, args, result)
    source = page["url"] if page else f"{tool} {json.dumps(args or {}, default=str, ensure_ascii=False)[:160]}"
    if page and page.get("date_shown"):
        source += f" ({page['date_shown']})"
    into.append({"source": source, "text": text})
    while len(into) > 1 and sum(len(e["text"]) for e in into) > MAX_KEPT:
        into.pop(0)


def conversation(messages: list) -> str:
    """Everything else the agent was given: its instructions, what was said, and tool results
    from earlier turns. Not the reply being checked, which is the last message."""
    out = []
    for m in messages[:-1]:
        out.append(getattr(m, "instructions", None) or "")
        for p in m.parts:
            if p.part_kind in ("user-prompt", "text", "tool-return"):
                out.append(_flat(p.content))
    return "\n".join(dict.fromkeys(x for x in out if x))


def worth_it(reply: str, read: list[dict], notes: str) -> bool:
    return len(reply.strip()) >= MIN_REPLY and (bool(notes.strip()) or sum(len(e["text"]) for e in read) >= MIN_READ)


def room(window: int) -> int:
    """Characters of what was read to show a model with this context window."""
    return max(MIN_SHOWN, min(MAX_SHOWN, int(window * 3.5 * WINDOW_SHARE)))


# --------------------------------------------------------------------------- choosing passages

_WORD = re.compile(r"\d[\d.,:]*\d|\d+|[^\W\d_][\w'’-]{2,}")
_COMMON = set("the and for that with this from have has had was were are been its his her their they them which who "
              "will would could should than then into over about after before more most also not but you your our "
              "out all any can may one two said says say there here when where what while per".split())
_MD = re.compile(r"\[([^\]]*)\]\([^)]*\)|https?://\S+|[*_`#>|]+")


def _terms(text: str) -> list[str]:
    return [w for w in (m.lower().rstrip(".,:") for m in _WORD.findall(_MD.sub(r" \1 ", text))) if w not in _COMMON]


def _passages(text: str) -> list[str]:
    out, cur = [], ""
    for line in re.split(r"\n+", text):
        line = line.strip()
        while len(line) > PASSAGE * 2:  # one long line: cut it at a sentence
            cut = line.rfind(". ", PASSAGE // 2, PASSAGE * 2) + 1 or PASSAGE * 2
            line, rest = line[:cut], line[cut:].strip()
            if cur:
                out.append(cur)
            out.append(line)
            cur, line = "", rest
        if cur and len(cur) + len(line) > PASSAGE:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}".strip()
    return [*out, cur] if cur else out


def _claims(reply: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?;])\s+|\n+", reply) if len(_terms(s)) >= 3]


def _docs(read: list[dict]) -> list[dict]:
    return [{"source": e["source"], "text": p, "at": (i, j)}
            for i, e in enumerate(read) for j, p in enumerate(_passages(e["text"]))]


def _rank(docs: list[dict], claims: list[str]) -> list[list[dict]]:
    """For each claim, the passages closest to it, best first."""
    for d in docs:
        # The address counts too: a page about a strike may only call it "the attack".
        d["terms"] = {*_terms(d["text"]), *_WORD.findall(re.sub(r"https?|www|com", " ", d["source"].lower()))}
    seen = Counter(t for d in docs for t in d["terms"])
    rare = {t: math.log(1 + len(docs) / n) for t, n in seen.items()}

    def score(d: dict, terms: set[str]) -> float:
        return sum(rare[t] for t in terms & d["terms"]) / (1 + len(d["terms"]) / 80)
    out = []
    for claim in claims:
        terms = set(_terms(claim))
        out.append([d for d in sorted(docs, key=lambda d: -score(d, terms))[:PER_CLAIM] if score(d, terms) > 0])
    return out


def choose(reply: str, read: list[dict], limit: int) -> list[dict]:
    """The passages closest to what the reply says, in the order they were read: the best few
    for each of its claims first, so a long report doesn't crowd out a short one."""
    docs = _docs(read)
    if sum(len(d["text"]) for d in docs) <= limit:
        return docs
    ranked = _rank(docs, _claims(reply))
    picked: dict[tuple, dict] = {}
    size = 0
    for place in range(PER_CLAIM):
        for best in ranked:
            if place < len(best) and best[place]["at"] not in picked:
                d = best[place]
                if size + len(d["text"]) <= limit:
                    picked[d["at"]] = d
                    size += len(d["text"])
    return [picked[k] for k in sorted(picked)]


def prompt(request: str, reply: str, read: list[dict], notes: str, limit: int) -> str:
    shown = choose(reply, read, limit)
    rows, last = [], None
    for n, d in enumerate(shown, 1):
        d["n"] = n
        if d["source"] != last:
            rows.append(f"\n[{d['source']}]")
            last = d["source"]
        rows.append(f"P{n}: {d['text']}")
    kept = notes.strip()
    if len(kept) > MAX_NOTES:
        kept = kept[:MAX_NOTES] + "…"
    # Which passages belong to which claim. Having to find them itself took qwen4 twice as long.
    claims = _claims(reply)
    where = []
    for claim, best in zip(claims, _rank(shown, claims)):
        if best:
            start = " ".join(_MD.sub(r" \1 ", claim).split()).lstrip("-• ")[:90]
            where.append(f"- {start}… : " + ", ".join(f"P{d['n']}" for d in best[:POINTERS]))
    return (f"The request:\n{request.strip()[:3000]}\n\nThe writer's notes:\n{kept or '(none)'}\n\n"
            f"Passages from what was read:\n{chr(10).join(rows).strip() or '(none)'}\n\n"
            f"The draft reply:\n{reply.strip()}"
            + (f"\n\nWhere to look for each claim (the closest passages):\n{chr(10).join(where)}" if where else ""))


# --------------------------------------------------------------------------- what counts


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", _MD.sub(r" \1 ", text or "").lower()))


def _said(quote: str, texts: list[str]) -> bool:
    """Whether a quote is really in one of the texts (already _plain): whole, or most of it
    in runs of four words, since models drop a word or put in an ellipsis."""
    q = _plain(quote)
    words = q.split()
    if len(words) < 3:
        return False
    if any(q in t for t in texts):
        return True
    runs = [" ".join(words[i:i + 4]) for i in range(max(1, len(words) - 3))]
    return any(sum(r in t for r in runs) >= 0.7 * len(runs) for t in texts)


# Two quotes given as one: "..." / "...", or with the middle left out.
_JOINED = re.compile(r"[\"”]\s*(?:/|;|,|\+|&|and|vs\.?)?\s*(?:P\d+:?\s*)?[\"“]|\s/\s|;\s|\.{3}|…|\s\|\s")


def _quotes(text: str, texts: list[str]) -> list[str]:
    """The parts of a quote that are really in one of the texts. Seen while building this: a
    check that was right quoted two passages at once, and was thrown out for it."""
    if _said(text, texts):
        return [text]
    return [q.strip(" \"“”'") for q in _JOINED.split(text) if q and _said(q, texts)]


_DIGITS = re.compile(r"\d[\d.,]*\d|\d")
_NAME = re.compile(r"(?<![.!?:] )(?<!^)\b[A-Z][\w'’-]{2,}")


def _unknown(claim: str, known: str) -> list[str]:
    """The figures and names in a claim that appear nowhere in what's known."""
    flat = known.lower()
    figures = {f for f in _DIGITS.findall(claim)}
    names = {n for n in _NAME.findall(_MD.sub(r" \1 ", claim))}
    return ([f for f in figures if not re.search(rf"(?<![\d.,]){re.escape(f)}(?!\d)", known)]
            + [n for n in names if n.lower() not in flat])


def findings(answer: str, reply: str, read: list[dict], notes: str, known: str = "") -> list[dict]:
    """The check's answer, less everything that doesn't hold up. `known`: the conversation."""
    answer = re.sub(r"<think>.*?</think>", "", answer or "", flags=re.S | re.I)
    said, texts = [_plain(reply)], [_plain(e["text"]) for e in read]
    everything = "\n".join([known, notes, *(e["text"] for e in read)])
    out: list[dict] = []
    for line in answer.splitlines():
        cells = [c.strip().strip("\"“”") for c in line.strip().lstrip("-*0123456789. ").split("|")]
        kind = cells[0].strip("* ").upper()
        if kind not in ("WRONG", "UNSUPPORTED") or len(cells) < 3 or not _said(cells[1], said):
            continue
        claim, why = cells[1], cells[2]
        if any(_plain(f["claim"]) == _plain(claim) for f in out):
            continue
        if kind == "WRONG":
            quote = " | ".join(cells[3:]).strip()
            if real := _quotes(quote, texts):
                sources = [next(e["source"] for e, t in zip(read, texts) if _said(q, [t])) for q in real]
                out.append({"kind": "wrong", "claim": claim, "why": why, "quote": "\" and \"".join(real),
                            "source": ", ".join(dict.fromkeys(sources))})
            elif real := _quotes(quote, [_plain(notes)]):
                quote = "\" and \"".join(real)
                # Only a note says so, and a note can be what's wrong: with the passage closest
                # to both, for the agent to judge by.
                near = _rank(_docs(read), [f"{claim} {quote}"])[0][:1]
                out.append({"kind": "note", "claim": claim, "why": why, "quote": quote, "near": near})
        elif missing := _unknown(claim, everything):
            out.append({"kind": "unsupported", "claim": claim, "why": why, "missing": missing[:5]})
    return out[:MAX_FINDINGS]


_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_DAY = r"\b(?P<day>(?:Mon|Tues?|Wed(?:nes)?|Thur?s?|Fri|Sat(?:ur)?|Sun)(?:day)?)\b\.?,?\s+(?:the\s+)?"
_MONTH = r"(?P<month>(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)[a-z]*)\b\.?"
_NUM = r"(?P<num>\d{1,2})(?:st|nd|rd|th)?\b(?![:.]\d)"
_YEAR = r"(?:,?\s+(?P<year>20\d\d|19\d\d))?"
_DATED = [re.compile(_DAY + _MONTH + r"\s+" + _NUM + _YEAR), re.compile(_DAY + _NUM + r"\s+(?:of\s+)?" + _MONTH + _YEAR)]


def weekdays(text: str, today: date) -> list[dict]:
    """Dates whose weekday is wrong. A date without a year is taken as the one nearest today."""
    out: list[dict] = []
    for pattern in _DATED:
        for m in pattern.finditer(re.sub(r"[*_]+", "", text or "")):
            month = _MONTHS.index(m["month"][:3].lower()) + 1
            years = [int(m["year"])] if m["year"] else [today.year - 1, today.year, today.year + 1]
            dates = []
            for y in years:
                try:
                    dates.append(date(y, month, int(m["num"])))
                except ValueError:  # February 30, or the 29th in most years
                    continue
            if not dates:
                continue
            when = min(dates, key=lambda d: abs((d - today).days))
            real = _DAYS[when.weekday()]
            if not real.startswith(m["day"].lower()[:3]) and all(f["claim"] != m.group(0) for f in out):
                out.append({"kind": "weekday", "claim": m.group(0),
                            "why": f"{when:%B} {when.day}, {when.year} is a {real.capitalize()}."})
    return out[:MAX_FINDINGS]


def unlinked(reply: str, pages: list[dict]) -> list[dict]:
    """The pages a reply could link, when it rests on some and links none of them."""
    if len(reply.strip()) < MIN_REPLY or not pages:
        return []
    linked = opened.links(reply)
    if any(opened.key(p["url"]) in linked or p.get("asked") and opened.key(p["asked"]) in linked for p in pages):
        return []
    return pages[:20]


def nudge(found: list[dict], pages: list[dict]) -> str:
    """What goes back to the agent, or ""."""
    parts = []
    if found:
        rows = []
        for f in found:
            rows.append(f"- You wrote: \"{f['claim'][:300]}\"\n  {f['why'][:300]}")
            if f["kind"] == "wrong":
                rows.append(f"  What you read says: \"{f['quote'][:400]}\" ({f['source'][:400]})")
            elif f["kind"] == "note":
                rows.append(f"  Your note says: \"{f['quote'][:400]}\". The note may be what's wrong: go by the source."
                            + "".join(f"\n  The closest passage you read: \"{d['text'][:600]}\" ({d['source'][:200]})" for d in f["near"]))
            elif f["kind"] == "weekday":
                rows.append("  Check in what you read whether the day or the date is right.")
            else:
                rows.append(f"  Nothing you read, noted or were told has: {', '.join(f['missing'])}")
        parts.append("Your reply was compared with your notes and with what you read, and these claims don't match:\n"
                     + "\n".join(rows) + "\nGo through them one by one. Fix each that's wrong, in the opening summary "
                     "too, and say who claims something when it isn't confirmed. Leave out what you can't back up, "
                     "unless you worked it out yourself: then say how. Where what you wrote is right after all, keep it.")
    if pages:
        parts.append("Your reply links none of the web pages you read. Link each one it rests on, next to what it "
                     "supports, unless the user asked for no links:\n"
                     + "\n".join(f"- {p.get('title') or 'Page'}: {p['url']}" for p in pages))
    if parts:
        parts.append("Change only what these points need, and what depends on it. Keep the rest as it was, at the same "
                     "length, and don't add a section about what was checked or left out.")
    return "\n\n".join(parts)
