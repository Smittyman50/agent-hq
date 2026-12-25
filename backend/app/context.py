"""Long conversations: keeping each model call inside the agent's context window.

A model only sees as much as its context window holds, and Ollama silently drops whatever
doesn't fit. Ollama's window is set on the server (OLLAMA_CONTEXT_LENGTH, a Modelfile's
num_ctx, or a default from the GPU's memory: 4K, 32K or 256K); its OpenAI-compatible endpoint,
which Agent HQ uses, can't change it per request. So Agent HQ works out each agent's window
and fits the conversation into it:

* **Compaction, between turns.** When the history plus the agent's instructions would take
  more than a set share of the window, the older turns are summarised (by the agent's own
  model, or one you pick) and replaced by that summary; the most recent turns stay word for
  word. The conversation shows a note with the summary.
* **Trimming, within a turn.** During a long run of tool calls, the model's earlier
  thinking is cut to its gist (only its latest step's reasoning is sent back whole), and older tool
  results are shortened, harder as the run approaches the window. The budget leaves room
  for the reply (the agent's max output tokens). It's done in batches, not on every request:
  a model server only reuses its cached prompt up to the first change (see make_trimmer).
* **What's only for this turn** (recalled memories and documents, skills that may fit, the
  time) goes in front of the user's message, not in the instructions, so those stay the same
  from run to run and the server can reuse them too (see turn_context).
* **A warning** when an agent's instructions alone (its prompt, your profile, skills,
  memories, knowledge excerpts) leave too little room, which means Ollama is already
  cutting them.

The window: the agent's own setting (Settings → Agents), else the provider's window for
that model (Models page; saved there too when a server's refusal states it), else what the
provider reports (Ollama: the loaded model's context, else the Modelfile's num_ctx; vLLM:
max_model_len), else a default (4,096 for Ollama, the smallest it picks; 128K for cloud
providers). A limit a server has stated in a refusal wins over anything larger.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import re
import time
from typing import Any

from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from . import db, kept
from .models import AgentDef, ModelProvider, ProviderKind, SystemSetting

log = logging.getLogger("agent_hq.context")

DEFAULTS: dict[str, Any] = {
    "compaction": True,
    "trigger_ratio": 0.75,       # compact when a call would use more than this share of the window
    "keep_ratio": 0.4,           # share of the history budget kept word for word (recent turns)
    "summary_max_tokens": 1200,  # how long a summary may be
    "reserve_tokens": 2000,      # room for tool definitions and the reply
    "local_window": 4096,        # Ollama window when the server can't tell us
    "cloud_window": 128000,      # cloud providers' window when not set
    "provider_id": None,         # summary model (none = the agent's own model)
    "model": "",
    "warn_overflow": True,
    # Huddles (app/huddles.py): turns agents may set off by @mentioning each other after
    # one message of yours (0 = agents' mentions don't start turns).
    "huddle_agent_turns": 3,
    # The huddle router (app/huddle_router.py): its model (none = the lead's own), and how
    # long it may take before the lead answers instead.
    "huddle_router_provider_id": None,
    "huddle_router_model": "",
    "huddle_router_seconds": 10,
}

SUMMARY_PREFIX = "[Summary of our earlier conversation, written to save space. It replaces the older messages.]\n"
SUMMARY_ACK = "Understood. I have the summary of our earlier conversation."
DROPPED_NOTE = ("[Earlier messages in this conversation were removed to fit the model's context "
                "window; a summary couldn't be written. Ask the user if you need something from them.]")


def get_settings() -> dict[str, Any]:
    with db.session() as s:
        row = s.get(SystemSetting, "conversations")
    return {**DEFAULTS, **(row.value if row else {})}


def save_settings(values: dict[str, Any]) -> dict[str, Any]:
    merged = {**get_settings(), **{k: v for k, v in values.items() if k in DEFAULTS}}
    merged["trigger_ratio"] = min(0.95, max(0.3, float(merged["trigger_ratio"])))
    merged["keep_ratio"] = min(0.8, max(0.1, float(merged["keep_ratio"])))
    for k, lo, hi in (("summary_max_tokens", 200, 8000), ("reserve_tokens", 0, 32000),
                      ("local_window", 1024, 1_048_576), ("cloud_window", 4096, 4_000_000),
                      ("huddle_agent_turns", 0, 10), ("huddle_router_seconds", 2, 60)):
        merged[k] = min(hi, max(lo, int(merged[k])))
    with db.session() as s:
        row = s.get(SystemSetting, "conversations") or SystemSetting(key="conversations")
        row.value = merged
        s.add(row)
        s.commit()
    return merged


# --------------------------------------------------------------------------- sizes


def tokens(text: str) -> int:
    """A rough token count (about 3.5 characters a token; errs on the high side)."""
    return int(len(text) / 3.5) + 1


def _json_default(o: Any) -> str:
    # Images count as a fixed-size placeholder, not as their bytes.
    if getattr(o, "kind", None) == "binary":
        return "[image]" * 200  # roughly what an image costs a model (~1,500 tokens)
    return str(o)


def _part_text(p: Any) -> str:
    if isinstance(p, (UserPromptPart, TextPart)):
        c = p.content
        return c if isinstance(c, str) else json.dumps(c, default=_json_default)
    if isinstance(p, ToolCallPart):
        return f"{p.tool_name}({json.dumps(p.args, default=str) if not isinstance(p.args, str) else p.args})"
    if isinstance(p, ToolReturnPart):
        c = p.content
        return c if isinstance(c, str) else json.dumps(c, default=_json_default)
    return str(getattr(p, "content", ""))


def history_tokens(messages: list[ModelMessage]) -> int:
    return sum(tokens(_part_text(p)) + 4 for m in messages for p in m.parts)


def drop_old_thinking(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Leave out the model's thinking from all but its latest response.

    Seen 2026-12-07: Hi-Tech on qwen4 (reasoning High) sent all its earlier thinking back
    with every request: 26 blocks, about 97,000 characters, two thirds of a 47K-token
    prompt. The trim can't shorten thinking, so the run grew past the server's 64K window
    and failed. A model needs only the reasoning behind its latest step (Anthropic requires
    that one during tool use; Qwen's and OpenAI's own templates drop the rest anyway). A
    response that is nothing but thinking keeps it, so no assistant message goes out empty."""
    last = max((i for i, m in enumerate(messages) if isinstance(m, ModelResponse)), default=-1)
    out = list(messages)
    for i, m in enumerate(messages):
        if i == last or not isinstance(m, ModelResponse):
            continue
        if not any(isinstance(p, ThinkingPart) for p in m.parts):
            continue
        kept = [p for p in m.parts if not isinstance(p, ThinkingPart)]
        if kept:
            out[i] = dataclasses.replace(m, parts=kept)
    return out


# What's kept of each earlier thought: how it starts (what it's about) and how it ends (what
# came of it), and of all of them together, in share of the window.
THOUGHT_HEAD, THOUGHT_TAIL = 160, 340
THOUGHTS_SHARE = 0.10
THOUGHTS_STEP = 12  # dropped this many at a time, so the start of the prompt (the server's cache) changes rarely


def gist(thought: str) -> str:
    s = " ".join(thought.split())
    return s if len(s) <= THOUGHT_HEAD + THOUGHT_TAIL + 20 else f"{s[:THOUGHT_HEAD].strip()} … {s[-THOUGHT_TAIL:].strip()}"


def _can_shorten(p: ThinkingPart) -> bool:
    """Not signed, nor an item OpenAI stores under its own id: those must come back as sent."""
    return bool((p.content or "").strip()) and not p.signature and not (p.id or "").startswith("rs_")


def shorten_old_thinking(messages: list[ModelMessage], window: int | None) -> list[ModelMessage]:
    """Earlier thinking cut to its gist instead of left out, so a run remembers what it
    concluded.

    Seen 2026-12-16: with only the latest thought sent back (drop_old_thinking, for the
    overflow of 2026-12-07), an agent looking for a bug came to the faulty line seven times,
    each time as if for the first, and dismissed it seven times on the same wrong reasoning.
    "My previous notes got lost", it wrote. A thought that averaged 3,300 characters is now
    about 500, and all of them take at most THOUGHTS_SHARE of the window, oldest out first.

    A signed thought can't be changed (Anthropic and OpenAI check it), so those are left out
    as before."""
    room = int((window or 0) * THOUGHTS_SHARE * 3.5) // (THOUGHT_HEAD + THOUGHT_TAIL)
    if room < 1:
        return drop_old_thinking(messages)
    last = max((i for i, m in enumerate(messages) if isinstance(m, ModelResponse)), default=-1)
    old = [i for i, m in enumerate(messages) if i != last and isinstance(m, ModelResponse)
           and any(isinstance(p, ThinkingPart) and _can_shorten(p) for p in m.parts)]
    over = max(0, len(old) - room)
    keep = set(old[-(-over // THOUGHTS_STEP) * THOUGHTS_STEP:])
    out = drop_old_thinking(messages)
    for i in keep:
        m = messages[i]
        out[i] = dataclasses.replace(m, parts=[
            dataclasses.replace(p, content=gist(p.content)) if isinstance(p, ThinkingPart) else p
            for p in m.parts if not isinstance(p, ThinkingPart) or _can_shorten(p)])
    return out


_READ_STUB = "[earlier read of {path}: left out because the file was {why} later. Read it again for its current text.]"


def _norm(path: Any) -> str:
    import posixpath

    # As written: the workbench takes an absolute path as it is and a relative one in the
    # chat's workspace, so /work/x and x are different files.
    return posixpath.normpath(str(path or "").strip())


_SED_RANGE = re.compile(r"^(\d+)(?:,(\d+))?p$")
_HEAD_N = re.compile(r"^-(?:n)?(\d+)$")


def _file_op(name: str, args: dict) -> tuple[str, str, tuple[int, int]] | None:
    """What a tool call did to a file: ("read", path, (first, last)) with (0, 0) for the
    whole file, or ("change", path, (0, 0)). None for anything else.

    Covers the workbench's read_file, write_file and edit_file (any prefix), and the
    one-file shell reads models use in their place: cat f, sed -n 'a,bp' f, head and tail
    (seen 2026-12-07: 83 sed -n reads in one run).
    A command with pipes, redirects or several commands is left alone."""
    import shlex

    if name.endswith("write_file"):
        # A whole new file. Not edit_file: it changes a few lines, and making every read
        # of the file stale on each edit had the model re-read the whole file after
        # every edit (seen 2026-12-08: 70 reads of one 787-line file in 150 requests).
        # The edit's own result shows the changed lines, and a missed edit shows the
        # file's real text.
        if not args.get("path") or args.get("append"):
            return None
        return ("change", _norm(args.get("path")), (0, 0))
    if name.endswith("read_file"):
        if not args.get("path"):
            return None
        return ("read", _norm(args.get("path")),
                (int(args.get("start_line") or 0), int(args.get("end_line") or 0)))
    if not name.endswith("run_shell"):
        return None
    cmd = str(args.get("command") or "")
    if any(c in cmd for c in ";|&<>`$\n"):
        return None
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return None
    if len(argv) < 2:
        return None
    tool, path = argv[0], _norm(argv[-1])
    if path.startswith("-"):
        return None
    if tool == "cat" and len(argv) == 2:
        return ("read", path, (0, 0))
    if tool == "sed" and len(argv) == 4 and argv[1] == "-n" and (m := _SED_RANGE.match(argv[2])):
        first = int(m.group(1))
        return ("read", path, (first, int(m.group(2) or first)))
    if tool in ("head", "tail"):
        n = 10
        if len(argv) == 4 and argv[1] == "-n" and argv[2].isdigit():
            n = int(argv[2])
        elif len(argv) == 3 and (m := _HEAD_N.match(argv[1])):
            n = int(m.group(1))
        elif len(argv) != 2:
            return None
        return ("read", path, (1, n) if tool == "head" else (-n, -1))
    return None


def _covers(later: tuple[int, int], earlier: tuple[int, int]) -> bool:
    """Whether a later read (first, last; (0, 0) = whole file) includes an earlier one."""
    if later == (0, 0) or later == earlier:
        return True
    if earlier == (0, 0) or min(later + earlier) < 1:  # tail reads (negative) only match themselves
        return False
    return later[0] <= earlier[0] and (later[1] == 0 or (earlier[1] != 0 and later[1] >= earlier[1]))


def stub_superseded_reads(messages: list[ModelMessage]) -> list[ModelMessage]:
    """Leave out reads of a file that was read again, or changed, later in the history.

    Seen 2026-12-07: one run read discovery/merge.py 30 times. Each read stayed in the
    history next to the newer ones until the trim shortened them all alike, so the model
    lost the current text, wrote edits from memory of an old version (ten failed edits in
    two runs) and read the file yet again. A read is out of date once the file is written
    anew, or once a later read covers the same lines; leaving it out keeps room for the
    reads that are current. See _file_op for the calls that count."""
    calls: dict[str, tuple[str, str, tuple[int, int]]] = {}
    for m in messages:
        if isinstance(m, ModelResponse):
            for p in m.parts:
                if isinstance(p, ToolCallPart):
                    args = p.args
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except ValueError:
                            args = {}
                    op = _file_op(p.tool_name, args if isinstance(args, dict) else {})
                    if op and op[1] and op[1] != ".":
                        calls[p.tool_call_id] = op
    # Walk back from the newest: what each later call has already made out of date.
    changed: set[str] = set()                    # paths written or edited later
    reread: set[tuple[str, tuple[int, int]]] = set()  # (path, span) read later; (0, 0) = whole
    stale: dict[str, str] = {}                   # tool_call_id -> why
    for m in reversed(messages):
        if not isinstance(m, ModelRequest):
            continue
        for p in m.parts:
            if not isinstance(p, ToolReturnPart) or p.tool_call_id not in calls:
                continue
            kind, path, span = calls[p.tool_call_id]
            if kind == "change":
                changed.add(path)
                continue
            if path in changed:
                stale[p.tool_call_id] = "rewritten"
            elif any(_covers(later, span) for later_path, later in reread if later_path == path):
                stale[p.tool_call_id] = "read again"
            reread.add((path, span))
    if not stale:
        return messages
    out = list(messages)
    for i, m in enumerate(out):
        if not isinstance(m, ModelRequest):
            continue
        parts, hit = list(m.parts), False
        for j, p in enumerate(parts):
            if isinstance(p, ToolReturnPart) and p.tool_call_id in stale:
                stub = _READ_STUB.format(path=calls[p.tool_call_id][1], why=stale[p.tool_call_id])
                if p.content != stub:
                    parts[j], hit = dataclasses.replace(p, content=stub), True
        if hit:
            out[i] = dataclasses.replace(m, parts=parts)
    return out


DROPPED_PREFIX = "[Earlier tool calls in this run were removed to fit the context window: "
KEEP_EXCHANGES = 6
_DROPPED_N = re.compile(r"removed to fit the context window: (\d+)")


def _drop_old_exchanges(out: list[ModelMessage], budget_tokens: int, listed: bool = False) -> tuple[list[ModelMessage], int]:
    """Remove the oldest tool calls of the run, with their results, until the history fits.

    Seen 2026-12-07: a 166-call run had every result already cut to a few hundred
    characters, yet its calls and their wrappers still came to 49K tokens of a 65K window,
    and the server refused it. When shortening isn't enough, whole exchanges go (a model
    response of tool calls and the request holding their results), oldest first, keeping
    the latest KEEP_EXCHANGES and anything carrying a message from the user. One note,
    on the request before them, says how many went; it's updated, never repeated, since
    the trimmed history replaces the run's own."""
    total = 0
    while history_tokens(out) > budget_tokens:
        pairs = []
        for i in range(1, len(out) - 1):
            resp, req = out[i], out[i + 1]
            if not (isinstance(resp, ModelResponse) and isinstance(req, ModelRequest)):
                continue
            ids = {p.tool_call_id for p in resp.parts if isinstance(p, ToolCallPart)}
            if not ids or any(isinstance(p, UserPromptPart) for p in req.parts):
                continue
            if not all(isinstance(p, (ToolReturnPart, RetryPromptPart)) and p.tool_call_id in ids
                       for p in req.parts):
                continue
            pairs.append(i)
        if len(pairs) <= KEEP_EXCHANGES:
            break
        i = pairs[0]
        calls = sum(isinstance(p, ToolCallPart) for p in out[i].parts)
        total += calls
        out = out[:i] + out[i + 2:]
        # The note goes on the request just before the gap: out[i - 1] is a request,
        # since the dropped response followed one.
        before = i - 1
        if not isinstance(out[before], ModelRequest):
            continue
        parts = list(out[before].parts)
        k = next((k for k, p in enumerate(parts) if isinstance(p, UserPromptPart)
                  and isinstance(p.content, str) and p.content.startswith(DROPPED_PREFIX)), None)
        prior = int(_DROPPED_N.search(parts[k].content).group(1)) if k is not None else 0
        note = UserPromptPart(content=(
            f"{DROPPED_PREFIX}{prior + calls} of them, with their results. Files on disk are "
            "current and your notes still hold what you wrote down; read again anything you need."
            f"{' read_result() lists the longer results.' if listed else ''}]"))
        if k is None:
            parts.append(note)
        else:
            parts[k] = note
        out[before] = dataclasses.replace(out[before], parts=parts)
    return out, total


# --------------------------------------------------------------------------- this turn only

TURN_OPEN, TURN_CLOSE = "<turn-context>", "</turn-context>"
TURN_NOTE = ("Added by Agent HQ for this message, not written by the user. The user's message, or "
             "your task, comes after it.")
_TURN = re.compile(rf"\A{TURN_OPEN}\n.*?\n{TURN_CLOSE}\n\n", re.S)


def turn_context(*blocks: str) -> str:
    """What the model gets in front of a run's prompt, for that run only: the time, and what
    was recalled for this message. "" when there is nothing.

    It used to be in the instructions. Those come before the conversation, and a model server
    reuses its cached prompt only up to the first difference, so a new minute on the clock
    had it read the whole conversation again each turn, and other memories nearly all of the
    instructions each next action. Text inside that tries to close the block is defused."""
    body = "\n\n".join(b.strip() for b in blocks if b and b.strip())
    if not body:
        return ""
    body = re.sub(r"<(/?turn-context)", r"‹\1", body, flags=re.I)
    return f"{TURN_OPEN}\n{TURN_NOTE}\n\n{body}\n{TURN_CLOSE}\n\n"


def without_turn_context(content: Any) -> Any:
    """A prompt as it was before turn_context went in front of it."""
    if isinstance(content, str):
        return _TURN.sub("", content, count=1)
    if isinstance(content, (list, tuple)) and content and isinstance(content[0], str):
        return [_TURN.sub("", content[0], count=1), *content[1:]]
    return content


def drop_turn_context(messages: list[ModelMessage]) -> list[ModelMessage]:
    """The messages without it, for the saved history: a later turn has its own, and an old
    time or memories recalled for another question would only mislead."""
    out = list(messages)
    for i, m in enumerate(messages):
        if not isinstance(m, ModelRequest):
            continue
        parts = [dataclasses.replace(p, content=c) if isinstance(p, UserPromptPart)
                 and (c := without_turn_context(p.content)) != p.content else p for p in m.parts]
        if any(a is not b for a, b in zip(parts, m.parts)):
            out[i] = dataclasses.replace(m, parts=parts)
    return out


def reply_room(max_output_tokens: int | None, window: int) -> int:
    """Tokens to keep free for the model's reply: what it may write (thinking included),
    but never more than half the window, so a large limit on a small window can't leave
    the history no room at all. With no limit set, a tenth of the window."""
    if max_output_tokens and max_output_tokens > 0:
        return min(int(max_output_tokens), window // 2)
    return int(window * 0.1)


def turn_starts(messages: list[ModelMessage]) -> list[int]:
    """Where each turn begins: a request carrying the user's prompt. Cutting there never
    separates a tool call from its result."""
    return [i for i, m in enumerate(messages)
            if isinstance(m, ModelRequest) and any(isinstance(p, UserPromptPart) for p in m.parts)]


def is_summary(messages: list[ModelMessage]) -> bool:
    return bool(messages) and isinstance(messages[0], ModelRequest) and any(
        isinstance(p, UserPromptPart) and isinstance(p.content, str) and p.content.startswith(SUMMARY_PREFIX)
        for p in messages[0].parts)


# --------------------------------------------------------------------------- the window

_cache: dict[tuple[str, str], tuple[float, int | None, str]] = {}
_inputs: dict[tuple[str, str], frozenset[str]] = {}


async def model_inputs(p: ModelProvider, model: str) -> frozenset[str]:
    """What the server's model list says this model takes ("text", "image", "video"); empty when
    it doesn't say. The last answer is kept while the server can't be reached."""
    await detect_window(p, model)
    return _inputs.get((p.id, model), frozenset())


async def detect_window(p: ModelProvider, model: str) -> tuple[int | None, str]:
    """What the provider says the model's context window is, if it says."""
    import httpx

    from .llm import ollama_root

    key = (p.id, model)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < 600:
        return hit[1], hit[2]
    found, source = None, ""
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            if p.kind == ProviderKind.ollama:
                root = ollama_root(p)
                r = await c.get(f"{root}/api/ps")
                if r.status_code == 200:
                    for m in r.json().get("models") or []:
                        if model in (m.get("name"), m.get("model")) and m.get("context_length"):
                            found, source = int(m["context_length"]), "Ollama (the loaded model)"
                if found is None:
                    r = await c.post(f"{root}/api/show", json={"model": model})
                    if r.status_code == 200:
                        params = r.json().get("parameters") or ""
                        m = re.search(r"^\s*num_ctx\s+(\d+)", params, re.M)
                        if m:
                            found, source = int(m.group(1)), "Ollama (the model's num_ctx)"
            elif p.kind == ProviderKind.openai_compatible and p.base_url:
                r = await c.get(p.base_url.rstrip("/") + "/models",
                                headers={"Authorization": f"Bearer {p.api_key}"} if p.api_key else {})
                if r.status_code == 200:
                    for m in r.json().get("data") or []:
                        if m.get("id") == model:
                            takes = (m.get("architecture") or {}).get("input_modalities") or []
                            _inputs[key] = frozenset(str(x).lower() for x in takes)
                        if m.get("id") == model and (m.get("max_model_len") or m.get("context_length")):
                            found = int(m.get("max_model_len") or m.get("context_length"))
                            source = "the server's model list"
    except Exception as e:
        log.debug("context window detection failed for %s: %s", model, e)
    _cache[key] = (time.monotonic(), found, source)
    return found, source


# --------------------------------------------------------------------------- learned limits
# Seen 2026-12-07: Hi-Tech's window was blank, Basalt's model list didn't report one, and
# the 128K cloud default stood in for a server that holds 65,536. Nothing was trimmed and
# the run failed with "request exceeds the context window: prompt (49512 tokens) + max
# tokens (16384) exceeds the context (65536)". A refusal like that states the real limit,
# so remember it per provider and model: saved on the provider (model_context_windows, so
# it outlasts a restart and reaches every worker) and kept here for this process, used
# whenever it's smaller than the window worked out otherwise.

_learned: dict[tuple[str, str], int] = {}

_LIMIT_PATTERNS = (
    re.compile(r"exceeds the context(?: window)? \((\d+)\)", re.I),       # llama.cpp style (Basalt)
    re.compile(r"maximum context length is (\d+)", re.I),                 # vLLM, OpenAI
    re.compile(r"context (?:window|length|size) (?:of|is) (\d+)", re.I),
    re.compile(r"\bn_ctx(?:_slot)?\s*[=:]?\s*(\d+)", re.I),
)
_OVERFLOW = re.compile(r"context (?:window|length)|exceeds the context|n_ctx", re.I)


def _chain(exc: BaseException | None):
    seen: set[int] = set()
    stack = [exc]
    while stack:
        e = stack.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        yield e
        stack += [e.__cause__, e.__context__, *getattr(e, "exceptions", ())]


def overflow_limit(exc: BaseException | None) -> int | None:
    """The context window a model server's refusal names, if the error is one."""
    from pydantic_ai.exceptions import ModelContextWindowExceededError

    for e in _chain(exc):
        text = f"{e} {getattr(e, 'body', '') or ''} {getattr(e, 'message', '') or ''}"
        if not (isinstance(e, ModelContextWindowExceededError) or _OVERFLOW.search(text)):
            continue
        for pat in _LIMIT_PATTERNS:
            m = pat.search(text)
            if m and int(m.group(1)) >= 1024:
                return int(m.group(1))
    return None


def learn_window(provider_id: str | None, model: str | None, window: int) -> None:
    """Remember a model's window for this process."""
    if provider_id and model:
        _learned[(provider_id, model)] = int(window)


def remember_window(provider_id: str | None, model: str | None, window: int) -> str | None:
    """Remember a model's window and save it on its provider. Returns the provider's name
    when it was saved there."""
    learn_window(provider_id, model, window)
    if not (provider_id and model):
        return None
    try:
        with db.session() as s:
            p = s.get(ModelProvider, provider_id)
            if p is None:
                return None
            p.model_context_windows = {**(p.model_context_windows or {}), model: int(window)}
            s.add(p)
            s.commit()
            return p.name
    except Exception as e:  # the process still knows it
        log.warning("couldn't save the %s window for %s: %s", model, provider_id, e)
        return None


def learned_window(provider_id: str | None, model: str | None) -> int | None:
    return _learned.get((provider_id or "", model or ""))


async def window_for(agent: AgentDef, *, on_fallback: bool = False) -> tuple[int, str]:
    """The agent's context window in tokens, and where the number came from. A limit the
    model server has stated in a refusal wins over anything larger."""
    pid, model = ((agent.fallback_provider_id, agent.fallback_model) if on_fallback
                  else (agent.provider_id, agent.model))
    window, source = await _window_for(agent, pid, model, on_fallback)
    learned = learned_window(pid, model)
    if learned and learned < window:
        return learned, "the model server's own limit, from its refusal (set it on the agent to keep it)"
    return window, source


async def _window_for(agent: AgentDef, pid: str | None, model: str | None,
                      on_fallback: bool) -> tuple[int, str]:
    if agent.context_window and not on_fallback:
        return int(agent.context_window), "set on the agent"
    cfg = get_settings()
    p = None
    if pid:
        with db.session() as s:
            p = s.get(ModelProvider, pid)
    if p is not None:
        own = (p.model_context_windows or {}).get(model or "")
        if own:
            return int(own), f"set for {model} on the {p.name} provider"
        found, source = await detect_window(p, model)
        if found:
            return found, source
        if p.kind == ProviderKind.ollama:
            return int(cfg["local_window"]), "a guess: Ollama's smallest default (set it on the agent)"
        return int(cfg["cloud_window"]), "the default when the provider does not report one"
    return int(cfg["cloud_window"]), "the default"


# --------------------------------------------------------------------------- compaction


def transcript(messages: list[ModelMessage], clip: int = 600) -> str:
    """The messages as plain text for the summariser."""
    out = []
    for m in messages:
        for p in m.parts:
            if isinstance(p, UserPromptPart):
                text = p.content if isinstance(p.content, str) else _part_text(p)
                out.append(("Earlier summary:\n" + text[len(SUMMARY_PREFIX):]) if text.startswith(SUMMARY_PREFIX)
                           else f"User: {text}")
            elif isinstance(p, TextPart):
                if p.content.strip() and p.content != SUMMARY_ACK:
                    out.append(f"Assistant: {p.content}")
            elif isinstance(p, ToolCallPart):
                out.append(f"Assistant called {_part_text(p)[:clip]}")
            elif isinstance(p, ToolReturnPart):
                t = _part_text(p)
                out.append(f"Tool {p.tool_name} returned: {t[:clip]}{'…' if len(t) > clip else ''}")
    return "\n".join(out)


SUMMARY_RULES = """\
You compress the earlier part of a conversation between a user and an AI agent named
{name}, so the agent can carry on without the full text. Write a summary of at most
{max_words} words, in this order:
- What the user wants overall, and any standing instructions or preferences they gave.
- Decisions made and things that are done (with their results: names, hosts, numbers, IDs).
- Open questions and work still in progress.
- Facts discovered with tools that are likely to matter again.
Keep exact identifiers (hostnames, IPs, file paths, versions, ticket numbers). Leave out
small talk and anything superseded later. Write plain bullet points; no preamble."""


async def summarise(agent: AgentDef, text: str, window: int) -> tuple[str, str]:
    """A summary of `text`, in pieces that fit the summariser's window. Returns
    (summary, model description)."""
    from pydantic_ai import Agent

    from .llm import build_agent_model, build_model_for, describe_model

    from .thinking import own_model_settings

    cfg = get_settings()
    settings = None
    if cfg.get("model"):
        model = build_model_for(cfg.get("provider_id"), cfg["model"], "the summary model")
        name = describe_model(cfg.get("provider_id"), cfg["model"])
        piece_tokens = max(1500, int(cfg["cloud_window"] * 0.4))
    else:
        model, name = build_agent_model(agent), describe_model(agent.provider_id, agent.model)
        settings = await own_model_settings(agent)
        piece_tokens = max(800, int(window * 0.5) - int(cfg["summary_max_tokens"]))
    max_words = max(80, int(cfg["summary_max_tokens"] * 0.7))
    writer = Agent(model, instructions=SUMMARY_RULES.format(name=agent.name, max_words=max_words),
                   name=f"{agent.name} (summarising)", model_settings=settings)
    piece_chars = int(piece_tokens * 3.5)
    summary = ""
    for start in range(0, max(1, len(text)), piece_chars):
        chunk = text[start:start + piece_chars]
        prompt = (f"Summary so far:\n{summary}\n\nMore of the conversation:\n{chunk}" if summary
                  else f"The conversation:\n{chunk}")
        result = await writer.run(prompt)
        summary = str(result.output).strip()
    return summary, name


@dataclasses.dataclass
class Compaction:
    turns: int
    before: int
    after: int
    summary: str
    method: str  # summary | dropped
    model: str = ""


def _plan(messages: list[ModelMessage], budget: int, keep_ratio: float) -> int | None:
    """Where to cut so the kept recent turns fit their share; None if nothing can go."""
    starts = turn_starts(messages)
    if is_summary(messages):
        starts = [i for i in starts if i > 0]
    if len(starts) < 2:
        return None
    keep_budget = max(1, int(budget * keep_ratio))
    cut = starts[-1]  # always keep the latest turn
    for i in reversed(starts[:-1]):
        if history_tokens(messages[i:]) > keep_budget:
            break
        cut = i
    first_real = starts[0]
    return cut if cut > first_real or (is_summary(messages) and cut > 0) else None


async def compact(agent: AgentDef, messages: list[ModelMessage], *, budget: int,
                  window: int) -> tuple[list[ModelMessage], Compaction | None]:
    """Fit the history into `budget` tokens: summarise the older turns, keep the recent ones."""
    cfg = get_settings()
    before = history_tokens(messages)
    if not cfg["compaction"] or before <= budget:
        return messages, None
    cut = _plan(messages, budget, float(cfg["keep_ratio"]))
    if cut is None:
        return messages, None
    old, recent = messages[:cut], messages[cut:]
    turns = len([i for i in turn_starts(old) if not (i == 0 and is_summary(old))])
    try:
        summary, model = await summarise(agent, transcript(old), window)
        if not summary:
            raise ValueError("the summary came back empty")
        head: list[ModelMessage] = [ModelRequest(parts=[UserPromptPart(content=SUMMARY_PREFIX + summary)]),
                                    ModelResponse(parts=[TextPart(content=SUMMARY_ACK)])]
        method = "summary"
    except Exception as e:
        log.warning("summarising %s's conversation failed (%s); dropping older turns", agent.name, e)
        summary, model, method = "", "", "dropped"
        head = [ModelRequest(parts=[UserPromptPart(content=DROPPED_NOTE)]),
                ModelResponse(parts=[TextPart(content="Understood.")])]
    out = head + recent
    return out, Compaction(turns=turns, before=before, after=history_tokens(out), summary=summary,
                           method=method, model=model)


def calibration(messages: list[ModelMessage], fixed_tokens: int) -> float:
    """How much bigger the model says its prompts were than this module's estimate.

    tokens() guesses 3.5 characters a token and the fixed part is the instructions alone,
    but a model can count more (Qwen reads code and JSON at about 3) and every request also
    carries the tool definitions (Hi-Tech's 35 tools: some 19,000 characters, 5-6K tokens). Each response reports the
    tokens its request really took, so compare the latest one with the estimate for what
    was sent then. 1.0 when there is nothing to compare yet; never below 1, never above 2."""
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        real = getattr(getattr(m, "usage", None), "input_tokens", 0) or 0
        if isinstance(m, ModelResponse) and real > 0:
            # What was sent then: the trimmed history replaces the run's own.
            estimate = fixed_tokens + history_tokens(messages[:i])
            return min(2.0, max(1.0, real / max(estimate, 1)))
    return 1.0


# How much a trim that isn't forced has to free, in share of the window, and how far one that
# is forced goes, in share of what the history may take.
TRIM_WORTH = 0.15
TRIM_DOWN_TO = 0.6


def keeper(messages: list[ModelMessage], shelf: "kept.Shelf | None"):
    """For the trims below: puts a result they shorten aside (app/kept.py) and returns its
    name, or None for one that isn't kept. File reads aren't (read again, a file gives its
    current text), nor pictures."""
    if shelf is None:
        return None
    calls = {p.tool_call_id: p for m in messages if isinstance(m, ModelResponse)
             for p in m.parts if isinstance(p, ToolCallPart)}

    def keep(p: ToolReturnPart, text: str) -> str | None:
        if _has_binary(p.content):
            return None
        args = getattr(calls.get(p.tool_call_id), "args", None)
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"arguments": args}
        op = _file_op(p.tool_name, args if isinstance(args, dict) else {})
        return None if op and op[0] == "read" else shelf.put(p.tool_name, args, text)
    return keep


def shortened(p: ToolReturnPart, text: str, limit: int, keep=None, otherwise: str = "") -> str:
    """The first `limit` characters of a result, with a note that names the kept whole one.
    One shortened before already names it: what's left of it isn't kept in its place.
    `otherwise`: the note when it isn't kept, with {n} for its length."""
    before = kept.named_in(text)
    rid, n = before if before else (keep(p, text) if keep else None, len(text))
    if rid is None:
        return text[:limit] + otherwise.format(n=len(text))
    return text[:limit] + f'… [shortened from {n:,} characters to save space; read_result("{rid}") has all of it]'


def make_trimmer(budget_tokens: int, fixed_tokens: int = 0, window: int | None = None,
                 shelf: "kept.Shelf | None" = None):
    """A history processor for one run: the usual trim of old tool results, then harder
    trimming when the run is about to outgrow the window.

    budget_tokens is what the history may take by this module's estimate, after
    fixed_tokens (the instructions). The estimate is scaled by calibration(), so the real
    prompt (tool definitions and the model's own token counts included) stays inside.
    window, when known, sets how many recent tool results the usual trim keeps whole.
    The usual trim: old thinking to its gist, out-of-date file reads left out, old results
    and call arguments shortened.

    Trimmed in batches: a model server reuses its cached prompt up to the first change, so
    each trim makes it read everything after that spot again. Shortening one more result on
    each request, as this did until 2026-12-24, had it re-read most of a long run every
    time. Now the usual trim waits until it frees TRIM_WORTH of the window, and one that has
    to happen goes on to TRIM_DOWN_TO of the budget, so the next is many requests away. The
    trimmed history replaces the run's own, so in between nothing before the latest step
    changes.

    shelf: gets the whole text of each result a trim shortens, for the caller to save."""
    from .runtime import trim_old_tool_results

    worth = int(window * TRIM_WORTH) if window else 0

    def trim(messages: list[ModelMessage]) -> list[ModelMessage]:
        budget = 0
        if budget_tokens > 0:
            budget = budget_tokens
            scale = calibration(messages, fixed_tokens)
            if scale > 1.0:  # what fits once the estimate is corrected: scale * (fixed + history) <= total
                budget = int((budget_tokens + fixed_tokens) / scale) - fixed_tokens
            budget = max(budget, 1)
        size = history_tokens(messages)
        keep = keeper(messages, shelf)
        over = budget > 0 and size > budget
        usual = list(trim_old_tool_results(
            stub_superseded_reads(shorten_old_thinking(messages, window)), window=window, keep=keep))
        if not over and size - history_tokens(usual) < worth:
            if shelf is not None:
                shelf.items.clear()  # nothing was shortened after all
            return list(messages)
        return _trim_to(usual, budget, int(budget * TRIM_DOWN_TO), keep) if over else usual

    return trim


PROTECT_RECENT = 6  # results the trim reaches last: what the model is working with now
_SHORTENED = "… [shortened to fit the context window: about {n:,} characters. Read again only the part you need.]"


def _shorten(out: list[ModelMessage], i: int, j: int, limit: int, keep=None) -> bool:
    p = out[i].parts[j]
    if _has_binary(p.content):
        return False
    text = _part_text(p)
    if len(text) <= limit + 120 or text.startswith(("[earlier read of", )):
        return False
    parts = list(out[i].parts)
    parts[j] = dataclasses.replace(p, content=shortened(p, text, limit, keep, _SHORTENED))
    out[i] = dataclasses.replace(out[i], parts=parts)
    return True


def _trim_to(out: list[ModelMessage], budget_tokens: int, down_to: int | None = None,
             keep=None) -> list[ModelMessage]:
    """Trim until the history fits budget_tokens (by the estimate), oldest first. Older
    results and exchanges are trimmed on to down_to, so the next trim isn't right away; what
    the model is working with now is only cut as far as budget_tokens asks.

    Seen 2026-12-08: the old order cut every result but the newest two to 400
    characters at once, so reading a file's third chunk wiped out the first two, read
    a second earlier, and the model read them again: 70 reads of one file, 5 changes
    in 150 requests. Now the oldest results go first, one at a time, and only as far as
    needed; then the oldest exchanges; the latest PROTECT_RECENT results are cut last."""
    goal = min(budget_tokens, down_to) if down_to else budget_tokens
    if history_tokens(out) <= goal:
        return out
    out = list(out)
    returns = [(i, j) for i, m in enumerate(out) if isinstance(m, ModelRequest)
               for j, p in enumerate(m.parts) if isinstance(p, ToolReturnPart)]
    older, recent = returns[:-PROTECT_RECENT], returns[-PROTECT_RECENT:]
    for limit in (400, 120):
        for i, j in older:
            if _shorten(out, i, j, limit, keep) and history_tokens(out) <= goal:
                return out
    # Long tool-call arguments (whole files sent to write_file) count too: keep the
    # latest few whole.
    from .runtime import shorten_old_tool_calls
    out = shorten_old_tool_calls(out, keep=PROTECT_RECENT)
    if history_tokens(out) <= budget_tokens:
        return out
    out, _ = _drop_old_exchanges(out, goal, listed=keep is not None)
    if history_tokens(out) <= budget_tokens:
        return out
    # Only now the recent ones, oldest of them first, keeping the newest two longest.
    returns = [(i, j) for i, m in enumerate(out) if isinstance(m, ModelRequest)
               for j, p in enumerate(m.parts) if isinstance(p, ToolReturnPart)]
    for limit, whole in ((400, 2), (120, 1)):
        for i, j in returns[:-whole]:
            if _shorten(out, i, j, limit, keep) and history_tokens(out) <= budget_tokens:
                return out
    if history_tokens(out) > budget_tokens:
        out = shorten_old_tool_calls(out, keep=1)
    # Still too big: the newest results themselves don't fit (a full page snapshot of a
    # long web page can be 100k+ tokens). Sent whole, the model server would cut the
    # start of the prompt (instructions and the user's request) to make room, and the
    # model would answer the tool output instead of the user. Keep what fits.
    for i, j in reversed(returns[-2:]):
        over = history_tokens(out) - budget_tokens
        if over <= 0:
            break
        p = out[i].parts[j]
        if _has_binary(p.content):
            continue
        text = _part_text(p)
        room = max(tokens(text) - over, 250)  # tokens this result may keep
        size = int(room * 3.5 * 0.9)
        if size >= len(text):
            continue
        before = kept.named_in(text)
        rid, n = before if before else (keep(p, text) if keep else None, len(text))
        rest = (f' All {n:,} characters are kept: read_result("{rid}", find="a word") shows where it '
                'comes up, without calling the tool again.') if rid else ""
        parts = list(out[i].parts)
        parts[j] = dataclasses.replace(p, content=text[:size] + (
            f"\n… [cut: this {p.tool_name} result was about {tokens(text):,} tokens, more than "
            "your context window has room for; only the start is shown. Ask for less: a "
            "narrower tool or query, or for a web page, a screenshot or a specific element "
            f"instead of the whole page.{rest}]"))
        out[i] = dataclasses.replace(out[i], parts=parts)
    over = history_tokens(out) - budget_tokens
    if over > 0:
        # Nothing left that this trim can shorten: what remains is the conversation
        # itself. Sent anyway; the model server may refuse it or cut the start.
        log.warning("history still about %s tokens over its %s-token budget after trimming",
                    f"{over:,}", f"{budget_tokens:,}")
    return out


def _has_binary(content: Any) -> bool:
    items = content if isinstance(content, (list, tuple)) else [content]
    return any(getattr(c, "kind", None) == "binary" for c in items)
