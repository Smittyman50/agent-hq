"""Kept results: the full text of tool results that were shortened to fit the context window.

As a run grows, its older tool results are shortened (context.make_trimmer), and one too big
for the window is cut. The agent used to be told to call the tool again for the rest, which
takes time and can give another answer: a page that changed, a log that moved on. Now the
whole text is put aside first, what's left in the conversation names it, and read_result
gives the agent a part of it, or the places where a word comes up.

Not kept: file reads (reading the file again gives its current text, where a kept copy could
be out of date), pictures, and what read_result and read_notes return.

They live in Valkey only, never in Postgres, for one agent in one conversation:
  ahq:kept:<thread>:<agent>:<id>   the text, secrets masked as in traces (app/redact.py)
  ahq:keptlist:<thread>:<agent>    hash: id -> JSON (tool, args, chars, at)
They expire after a day, or AHQ_PAD_TTL_HOURS if that's longer, counted from their last use.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from typing import Any

from . import redact
from .config import settings

log = logging.getLogger("agent_hq.kept")

PAGE_CHARS = 8000          # what read_result returns at most per call
AROUND = 300               # characters shown on each side of a match
MATCHES = 8                # places shown per call
MAX_ONE = 1_000_000        # characters kept of one result
MAX_ALL = 20_000_000       # and of all of them for one agent in one conversation, oldest out first
LISTED = 40

# In what is left of a shortened result: how long it was, and the name of the kept one.
_NAMED = re.compile(r'([\d,]+) characters[^\[\]]*read_result\("(r[0-9a-f]{10})"')
_NOT_KEPT = ("read_result", "read_notes")


def named_in(text: str) -> tuple[str, int] | None:
    """The kept result a shortened one names in the note at its end, and its full length."""
    if not text.endswith("]"):
        return None
    found = _NAMED.findall(text[-700:])
    return (found[-1][1], int(found[-1][0].replace(",", ""))) if found else None


class Shelf:
    """The results one trim shortened, until they're saved. The name comes from the text, so
    shortening the same result again names the same one."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def put(self, tool: str, args: Any, text: str) -> str | None:
        """Put a result aside; returns its name, or None for one that isn't kept."""
        if tool in _NOT_KEPT:
            return None
        rid = "r" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:10]
        self.items[rid] = {"tool": tool, "args": args, "text": text}
        return rid

    async def save(self, r, thread_id: str, agent_id: str) -> None:
        """Save what was put aside. Never stops a run: a result that couldn't be saved is
        reported by read_result as gone, and the agent calls the tool again."""
        items, self.items = self.items, {}
        if not items:
            return
        try:
            await _save(r, _scope(thread_id, agent_id), items)
        except Exception as e:
            log.warning("couldn't keep %d shortened results: %s", len(items), e)


def _scope(thread_id: str, agent_id: str) -> str:
    return f"{thread_id}:{agent_id}"


def _key(scope: str, rid: str) -> str:
    return f"ahq:kept:{scope}:{rid}"


def _list(scope: str) -> str:
    return f"ahq:keptlist:{scope}"


def ttl() -> int:
    return max(24 * 3600, int(settings.pad_ttl_hours * 3600))


async def _save(r, scope: str, items: dict[str, dict]) -> None:
    known = {k: json.loads(v) for k, v in (await r.hgetall(_list(scope))).items()}
    for rid, it in items.items():
        text = redact.text(it["text"][:MAX_ONE])
        args = json.dumps(redact.value(it["args"]), default=str, ensure_ascii=False) if it["args"] else ""
        await r.set(_key(scope, rid), text, ex=ttl())
        known[rid] = {"tool": it["tool"], "args": args[:200], "chars": len(text), "at": time.time()}
        await r.hset(_list(scope), rid, json.dumps(known[rid]))
    total = sum(k["chars"] for k in known.values())
    for rid in sorted(known, key=lambda k: known[k]["at"]):
        if total <= MAX_ALL or rid in items:
            break
        total -= known[rid]["chars"]
        await r.delete(_key(scope, rid))
        await r.hdel(_list(scope), rid)
    await r.expire(_list(scope), ttl())


async def listing(r, thread_id: str, agent_id: str) -> list[dict]:
    """The kept results that are still there, newest first."""
    scope = _scope(thread_id, agent_id)
    known = {k: json.loads(v) for k, v in (await r.hgetall(_list(scope))).items()}
    out = []
    for rid in sorted(known, key=lambda k: -known[k]["at"])[:LISTED]:
        if await r.exists(_key(scope, rid)):
            out.append({"id": rid, "tool": known[rid]["tool"], "args": known[rid]["args"],
                        "characters": known[rid]["chars"]})
    return out


async def read(r, thread_id: str, agent_id: str, rid: str, *, find: str = "", start: int = 0) -> dict | None:
    """A part of a kept result, or None when it isn't there (any more)."""
    scope = _scope(thread_id, agent_id)
    text = await r.get(_key(scope, rid))
    if text is None:
        return None
    for k in (_key(scope, rid), _list(scope)):
        await r.expire(k, ttl())
    out = matches(text, find) if find.strip() else page(text, start)
    if redact.MASK in str(out):
        out["note"] = (f"{redact.MASK} stands for a value masked in this kept copy only. If you need "
                       "it, call the tool again.")
    return out


def page(text: str, start: int = 0) -> dict:
    start = min(max(0, int(start)), len(text))
    end = min(len(text), start + PAGE_CHARS)
    if end < len(text) and (nl := text.rfind("\n", end - 500, end)) > start:
        end = nl + 1  # a whole line, when one ends near there
    return {"characters": len(text), "text": text[start:end] or "(nothing more)",
            **({"next_start": end} if end < len(text) else {})}


def matches(text: str, find: str) -> dict:
    """The places where `find` comes up, with what's around them; close ones as one."""
    at = [m.start() for m in re.finditer(re.escape(find.strip()), text, re.I)]
    spans: list[list[int]] = []
    for i in at:
        a, b = max(0, i - AROUND), min(len(text), i + len(find) + AROUND)
        if spans and a <= spans[-1][1] and b - spans[-1][0] <= PAGE_CHARS // 2:
            spans[-1][1] = b
        else:
            spans.append([a, b])
    out: dict[str, Any] = {"characters": len(text), "found": len(at)}
    if not at:
        return {**out, "hint": "It isn't in there in those words. Try a shorter word, or read it from start=0."}
    shown, size = [], 0
    for a, b in spans[:MATCHES]:
        if shown and size + b - a > PAGE_CHARS:
            break
        shown.append({"start": a, "text": text[a:b]})
        size += b - a
    out["places"] = shown
    if len(shown) < len(spans):
        out["more"] = f"{len(spans) - len(shown)} more places: use a more specific word, or read on from a start"
    return out
