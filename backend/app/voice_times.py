"""How long each part of a spoken answer took, for Phoenix and the log.

The page measures what you notice (frontend/src/app/conversation.ts): from when you stop talking
to the first sound of the answer. It sends that here (POST /api/speech/times), and this adds what
only the server knows, so a slow answer can be traced to what made it slow:

  voice answer Duke           you stop talking -> the first sound
    listening                 -> what you said is written down and sent
      parakeet on Syrinx        writing it down (the rest is mostly the pause that says you're done)
    thinking                  -> the first sentence comes back
      getting ready             queue, memory, tools, until the model is asked
      working                   its requests and tools before the one that answers, colleagues included
      qwen4                     the request that answers, to its first sentence (or its end, after tools)
      checking the reply        from the end of the reply until it may be said
    speaking                  -> the first sound
      zonos on Syrinx           making it

It's a trace of its own in the conversation's session, linked to the turn's, like a next action
(telemetry.step_span). Without tracing there's still the line in the log.

The worker keeps its moments in Valkey (ahq:voice:<job_id>, an hour). The page only sends durations
and how long ago the sound began, so its clock doesn't matter. The worker's and the API's do: when
they don't fit between the page's times, as after a message sent into a running turn, thinking isn't
divided.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.propagate import extract

from . import telemetry

log = logging.getLogger("agent_hq.voice")

KEPT = 3600
SLACK = 1.0  # seconds the clocks and the network may be off


def _key(job_id: str) -> str:
    return f"ahq:voice:{job_id}"


async def note(r: Any, job_id: str, **what: Any) -> None:
    """Keep something about a turn. Never fails it."""
    try:
        await r.hset(_key(job_id), mapping={k: str(v) for k, v in what.items()})
        await r.expire(_key(job_id), KEPT)
    except Exception as e:
        log.debug("couldn't note %s of job %s: %s", list(what), job_id, e)


async def asked(r: Any, job_id: str, model: str) -> None:
    """A model is asked before anything was said: the first time ends getting ready, the last one answers."""
    try:
        now = str(time.time())
        await r.hsetnx(_key(job_id), "asked", now)
        await note(r, job_id, answering=now, model=model)
    except Exception as e:
        log.debug("couldn't note a request of job %s: %s", job_id, e)


def _thinking(at: dict[str, str], sent: float, said: float) -> list[tuple[str, float, float]]:
    """What the time from your words to the first sentence went to: [(what, from, to)]."""
    try:
        first, answering, out = (float(at[k]) for k in ("asked", "answering", "said"))
    except (KeyError, ValueError):
        return []
    if not (sent - SLACK <= first <= answering <= out <= said + SLACK):
        return []
    written = min(max(float(at.get("written") or out), answering), out)
    fit = lambda t: min(max(t, sent), said)  # noqa: E731
    parts = [("getting ready", sent, first), ("working", first, answering), ("model", answering, written),
             ("checking the reply", written, said if written < out else written)]
    return [(name, fit(a), fit(b)) for name, a, b in parts if b - a >= 0.1 or name in ("getting ready", "model")]


async def report(r: Any, job: Any, agent_name: str, *, listen: float, think: float, speak: float, ago: float,
                 heard: dict[str, Any], spoke: dict[str, Any]) -> dict[str, float]:
    """Log and trace one spoken answer, and return its parts in seconds. `heard` and `spoke`: what did it
    (`by`) and how long it took (`ms`), with `seconds` of sound and `chars` said."""
    at = await r.hgetall(_key(job.id))
    sound = time.time() - ago
    said = sound - speak
    sent = said - think
    quiet = sent - listen
    model = at.get("model") or "?"
    inside = _thinking(at, sent, said)
    parts = {"total": listen + think + speak, "listening": listen, "thinking": think, **{n: b - a for n, a, b in inside}, "speaking": speak}
    log.info("voice answer from %s, job %s: %s (heard by %s in %.2f s, answered by %s, spoken by %s, first sound in %.2f s)",
             agent_name, job.id, _list(parts), heard["by"] or "?", heard["ms"] / 1000, model, spoke["by"] or "?", spoke["ms"] / 1000)

    tracer = trace.get_tracer(telemetry.TRACER)
    same = {"session.id": job.origin_thread_id, "agent_hq.agent": agent_name, "agent_hq.agent_id": job.assignee_agent_id,
            "agent_hq.job_id": job.id, "openinference.span.kind": "CHAIN"}
    turn = trace.get_current_span(extract({"traceparent": at.get("trace") or ""}, otel_context.Context())).get_span_context()

    def span(name: str, start: float, end: float, parent: Any = None, links: Any = None, **attrs: Any) -> Any:
        inside_of = trace.set_span_in_context(parent) if parent is not None else otel_context.Context()  # none: a trace of its own
        s = tracer.start_span(name, context=inside_of, start_time=int(start * 1e9), links=links, attributes={**same, **attrs})
        s.set_status(trace.Status(trace.StatusCode.OK))
        s.end(end_time=int(max(start, end) * 1e9))
        return s
    root = span(f"voice answer {agent_name}", quiet, sound,
                links=[trace.Link(turn, {"agent_hq.link": "the turn that made this answer"})] if turn.is_valid else [],
                **{"input.value": job.task[:4000], "output.value": _list(parts),
                   **{f"agent_hq.voice.{k.replace(' ', '_')}_s": round(v, 3) for k, v in parts.items()},
                   "agent_hq.voice.heard_by": heard["by"], "agent_hq.voice.model": model,
                   "agent_hq.voice.spoken_by": spoke["by"], "agent_hq.voice.voice": spoke["voice"]})
    listening = span("listening", quiet, sent, root, **{"output.value": f"{heard['seconds']:.1f} s of sound"})
    if heard["ms"]:
        span(heard["by"] or "writing it down", max(quiet, sent - heard["ms"] / 1000), sent, listening)
    thinking = span("thinking", sent, said, root)
    for name, a, b in inside:
        span(model if name == "model" else name, a, b, thinking)
    speaking = span("speaking", said, sound, root, **{"output.value": f"{spoke['chars']} characters"})
    if spoke["ms"]:
        span(spoke["by"] or "making the sound", max(said, sound - spoke["ms"] / 1000), sound, speaking)
    return parts


def _list(parts: dict[str, float]) -> str:
    return ", ".join(f"{k} {v:.2f} s" for k, v in parts.items())
