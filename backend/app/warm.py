"""What a worker gets ready when it starts, so that your first question doesn't wait for it.

Some things are only done once in a process, the first time they're needed, and everything else in
it waits meanwhile. Seen 2026-12-27 and 28, in voice mode: the first question after a deploy took
2 seconds to reach the model and the next one 0.3. Two things did most of it:

* the code that talks to model servers, which Python loads when the first model is set up (_models);
* what each question is compared with to find fitting memories and skills (skills.warm).

Nothing is asked of a model here. What fails is done with the first question, as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from sqlmodel import select

from . import db, skills
from .llm import build_model_for
from .models import AgentDef

log = logging.getLogger(__name__)


def _models() -> int:
    """Set up each model your agents use, and let go of it. Returns how many."""
    with contextlib.suppress(Exception):  # the price list behind each request's cost
        import genai_prices.data  # noqa: F401
    with db.session() as s:
        agents = s.exec(select(AgentDef).where(AgentDef.enabled == True, AgentDef.is_subagent == False)).all()  # noqa: E712
        used = {(pid, model) for a in agents for pid, model in (
            (a.provider_id, a.model), (a.talk_provider_id, a.talk_model), (a.fallback_provider_id, a.fallback_model))
            if pid and model}
    n = 0
    for pid, model in sorted(used):
        try:
            build_model_for(pid, model, "warm-up")
            n += 1
        except Exception as e:  # turned off, or not signed in: its agent says so when it's asked
            log.info("couldn't set up %s yet: %s", model, e)
    return n


async def warm() -> None:
    try:
        await asyncio.to_thread(_models)  # beside the work that may already be waiting
    except Exception as e:
        log.info("couldn't set up the models yet: %s", e)
    await skills.warm()
