"""Watching videos: a model that takes video answers a question about one, for any agent.

Tool: watch_video(video, question, start, end), for a file in the conversation or one on the
agent's workbench or desktop. An agent has it when a model of its own takes video: its
vision model, else its main model (watcher). There's no setting: the server's model list says
what each model takes (`architecture.input_modalities`, as OpenRouter and Basalt report it).

The question is always a request of its own, like ask_image: the agent gets the answer as
text, and the video's tokens (some 12,000 for a minute of it) stay out of its conversation.

The clip is sent as an OpenAI-style `video_url` part (llm.CompatibleChatModel). An MP4 or WebM
goes as it is. Anything else (a phone's MOV, an animated GIF), part of a longer video, or a
sideways one is first rewritten as a small MP4. Servers look at a few frames a second and at
most so many in all, so a long video is seen coarsely: start and end give a closer look.
A short one is slowed down, or quick changes fall between those frames. Measured 2026-12-20 on
Basalt's qwen4: a colour every half second was told right 0 times in 4 at normal speed and 4
in 4 at half speed; every quarter second took 4 times slower. The model writes the times it
sees in brackets, and real_times turns them into times in the video.
Sound is dropped: these models don't hear it. All of that is app/video_file.py's, in a process
of its own.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from pydantic_ai import Agent, BinaryContent

from . import db
from .llm import build_model_for, vision_ref
from .models import AgentDef, ModelProvider

log = logging.getLogger("agent_hq.video")

MAX_SECONDS = 20 * 60    # watched in one go; the rest with another call
TIMEOUT = 180            # seconds to read and rewrite one
PROGRAM = Path(__file__).with_name("video_file.py")

WATCH_PROMPT = ("You are watching a video for an AI agent that cannot see it. You see frames of it, without sound. "
                "Answer the question precisely and concisely: what happens, in order, with times when they matter. Write "
                "every time as seconds from the start of what you see, in square brackets, like [12.5]. "
                "Don't say how long something lasts or how fast it is, since the video may be slowed down: give when it "
                "starts and ends. Quote "
                "any text or numbers exactly as shown. If the answer is not in the video, say so; don't guess."
                "\n\nQuestion: {q}")


class VideoError(ValueError):
    """A video that can't be watched. The message is for the agent."""


@dataclass
class Info:
    seconds: float
    width: int
    height: int


@dataclass
class Clip:
    data: bytes
    mime: str
    start: float
    end: float
    total: float   # of the whole video
    slow: int = 1  # how many times slower it's shown


async def watcher(agent: AgentDef) -> tuple[str, str] | None:
    """(provider id, model) of the agent's model that takes video, or None."""
    from . import context

    for pid, model in (vision_ref(agent), (agent.provider_id, agent.model)):
        if not (pid and model):
            continue
        with db.session() as s:
            p = s.get(ModelProvider, pid)
        if p is not None and p.enabled and "video" in await context.model_inputs(p, model):
            return pid, model
    return None


def clock(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def seconds_of(when: str | float | None) -> float | None:
    """"1:30", "0:01:30", "90" or "90s" in seconds; None when it isn't given."""
    text = str(when if when is not None else "").strip().lower().removesuffix("s")
    if not text:
        return None
    if not re.fullmatch(r"(?:\d+:){0,2}\d+(?:\.\d+)?", text):
        raise VideoError(f"{when!r} isn't a time: give seconds (90) or minutes and seconds (1:30)")
    out = 0.0
    for part in text.split(":"):
        out = out * 60 + float(part)
    return out


_STAMP = re.compile(r"\[\s*(\d+(?:\.\d+)?)\s*(?:s|sec|seconds)?\s*\]")


def real_times(answer: str, part: Clip) -> tuple[str, bool]:
    """The answer with its [12.5] times as times in the video, and whether it had any."""
    def real(m: re.Match) -> str:
        t = part.start + float(m[1]) / part.slow
        return f"{t:.1f} s" if t < 60 else clock(t) + (f".{int(t * 10) % 10}" if part.slow > 1 else "")
    out, n = _STAMP.subn(real, answer)
    return out, n > 0


def _run(data: bytes, **want) -> tuple[dict, bytes]:
    """app/video_file.py on this video, in a process of its own: see there for why."""
    try:
        # -P: its own folder isn't searched for modules, where ours would hide Python's
        r = subprocess.run([sys.executable, "-P", str(PROGRAM), json.dumps(want)], input=data, capture_output=True,
                           timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise VideoError("it took too long to read; try a shorter part of it") from None
    head, _, body = r.stdout.partition(b"\n")
    if r.returncode or not head:
        log.warning("video: couldn't be read (exit %s): %s", r.returncode, r.stderr.decode(errors="replace")[-500:])
        raise VideoError("it couldn't be read")
    out = json.loads(head)
    if "error" in out:
        raise VideoError(out["error"])
    return out, body


def info(data: bytes) -> Info | None:
    """Length and size of a video, or None when it isn't one."""
    try:
        return Info(**_run(data, do="info")[0])
    except VideoError:
        return None


def clip(data: bytes, start: float | None = None, end: float | None = None) -> Clip:
    """The video, or the part of it asked for, ready to send to a model."""
    head, body = _run(data, do="clip", start=start, end=end, most=MAX_SECONDS)
    return Clip(body, **head)


async def ask(agent: AgentDef, name: str, data: bytes, question: str, start: str = "", end: str = "",
              thread_id: str | None = None) -> dict:
    """The answer of the agent's model that takes video, and which part of it was watched."""
    who = await watcher(agent)
    if who is None:
        return {"error": "none of your models takes video right now. Tell the user you can't watch it; they can choose "
                         "a vision model that does under Settings → Agents → Vision."}
    try:
        part = await asyncio.to_thread(clip, data, seconds_of(start), seconds_of(end))
    except VideoError as e:
        return {"error": f"{name}: {e}"}
    r = await Agent(build_model_for(*who, f"{agent.name} (video)"), name=f"{agent.name} video", output_type=str).run(
        [WATCH_PROMPT.format(q=question), BinaryContent(data=part.data, media_type=part.mime)], conversation_id=thread_id)
    answer, timed = real_times(str(r.output).strip(), part)
    out = {"answer": answer, "watched": f"{clock(part.start)} to {clock(part.end)} of {clock(part.total)}"}
    notes = []
    if not timed and (part.start or part.slow > 1):
        notes.append("If the answer gives times, they count from " + clock(part.start)
                     + (f" and are {part.slow} times too long: it was shown slowed down." if part.slow > 1 else "."))
    elif part.slow > 1:
        notes.append(f"It was shown {part.slow} times slower: go by the times given, not by any length or speed the answer mentions.")
    if end in ("", None) and part.end < part.total - 1:
        notes.append(f"For the rest, call again with start={clock(part.end)}.")
    if part.end - part.start > 120:
        notes.append("A long part is seen coarsely, a frame every few seconds: for detail, watch a shorter one.")
    return out | ({"note": " ".join(notes)} if notes else {})
