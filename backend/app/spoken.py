"""Voice mode: a reply spoken while it's being written.

In voice mode (frontend/src/app/conversation.ts) you talk with an agent hands-free. Its messages
come marked `voice`, and the turn they start differs in four ways:

* **It's a conversation.** The agent is told that you hear the reply (NOTE), thinks less, and
  works in one run instead of planning next actions.
* **It can be another model** (for_talking): the agent's voice mode model, for speed. What's beyond
  it goes to the agent's own model, which also takes over when it fails.
* **Sentences go to the page as they're finished** ("reply_say" events beside the drafts of
  app/live_reply.py), so speech starts with the first one and not after the last.
* **A reply made with tools waits.** It may be sent back by the reply check, and what has been
  said can't be taken back. So once a tool was used nothing more is said until the reply is
  final. What the agent says before its first tool ("Let me look") is.

An event: {"type": "reply_say", "agent_id", "job_id", "n", "text", "voice", "model"}. `n` goes up
with each model request: after you talk over an agent, the page ignores what still comes with the
old one. {"done": true} ends it. {"type": "reply_waits"} comes when the agent goes on to use a tool:
there's nothing more to say for now, so the page can take what you say as said into silence, and
play the updates of app/spoken_updates.py.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from . import speech, voice_times
from .models import AgentDef

log = logging.getLogger(__name__)

NOTE = """The user is talking with you by voice and hears your reply read aloud. Answer the way you would say it: the answer first, in one to three short sentences. Give more only if they ask for it. Don't use lists, tables, headings or links. Something that has to be exact, like a command or an address, goes in a code block: that is shown in the chat and not read aloud.
Before you use a tool, say in a few words what you're about to do.
What they said was written down by a speech model, so a name may be misspelled: go by what makes sense."""

HUDDLE_NOTE = """Several agents are in this conversation, and the user hears you one after another, each in your own voice. Keep it to one or two sentences, and only add what the others haven't said. To hand something to another agent, end with @Name and your question."""

MOST = 1200  # characters said of one reply; the rest is pointed to

# A sentence's end is sure once the next one has begun. "1. " at the start of a line isn't one.
_END = re.compile(r"(?<!^\d)(?<!^\d\d)[.!?…][\"'”’)*_]*(?=\s+[\"'“‘(*_]*[A-Z0-9])")
_SOURCES = re.compile(r"^\W*(?:sources|references)\W*$", re.I | re.M)


def think_less(level: str | None) -> str | None:
    """The thinking level for a spoken turn: less, unless the agent already thinks that little."""
    return None if (level or "").lower() in ("off", "minimal", "low") else "less"


TALKING = "(talking)"  # as talk_model: this is for_talking's copy


def for_talking(agent: AgentDef) -> AgentDef:
    """The agent as it answers in voice mode: on its voice mode model, with its own model as the
    fallback, so it can escalate a question that needs more thought. A copy: never save it."""
    main = (agent.provider_id, agent.model)
    if not agent.talk_model or (agent.talk_provider_id, agent.talk_model) == main:
        return agent
    fast = AgentDef(**agent.model_dump())
    fast.provider_id, fast.model = agent.talk_provider_id, agent.talk_model
    fast.fallback_provider_id, fast.fallback_model = main
    fast.context_window = None  # it was set for its own model
    # Whether the voice mode model takes images isn't known: its own model looks at them, as before.
    if agent.vision_same_model or (agent.sees_images and not agent.vision_model):
        fast.vision_provider_id, fast.vision_model = main
    fast.vision_same_model = fast.sees_images = False
    fast.talk_provider_id, fast.talk_model = None, TALKING
    return fast


def is_talking(agent: AgentDef) -> bool:
    """Whether this is for_talking's copy, on its voice mode model."""
    return agent.talk_model == TALKING


def _whole(text: str) -> int:
    """How much of the text can be said already: up to the end of a line or a sentence, and nothing
    of a code block or a table that is still being written."""
    end = at = 0
    fence, table = "", False
    for line in text.splitlines(keepends=True):
        start, at = at, at + len(line)
        done, bare = line.endswith("\n"), line.strip()
        if bare.startswith(("```", "~~~")) and (not fence or bare.startswith(fence)):
            if not done:
                break
            fence = "" if fence else bare[:3]
            end = end if fence else at
        elif fence:
            continue
        elif bare.startswith("|"):
            table = True
        elif done:
            end, table = at, False
        elif bare:
            if table:
                end, table = start, False
            for m in _END.finditer(line):
                end = start + m.end()
    return end


class Speaker:
    """Says one turn's reply. Like the drafts it never fails the run."""

    def __init__(self, broker: Any, *, thread_id: str, agent_id: str, job_id: str, voice: str, model: str,
                 intro: str = "") -> None:
        self.broker, self.thread_id = broker, thread_id
        self.who = {"type": "reply_say", "agent_id": agent_id, "job_id": job_id}
        self.how = {"voice": voice, "model": model}
        self.intro = intro  # said before anything else: who this is, where two agents sound the same
        self.n = 0
        self.text = ""      # of this draft
        self.upto = 0       # how much of it has been said
        self.length = 0     # characters said in the whole turn
        self.last = ""
        self.quiet = False  # a tool was used: wait until the reply is final
        self.over = False   # enough was said, or only the sources are left
        self.until = 0.0    # when what was said is over, about (time.monotonic())

    def begin(self) -> None:
        self.n += 1
        self.text, self.upto, self.over = "", 0, self.length > MOST

    async def asked(self, model: str) -> None:
        """The model is asked now (for app/voice_times.py)."""
        if not self.length:
            await voice_times.asked(self.broker.r, self.who["job_id"], model)

    async def write(self, text: str) -> None:
        self.text += text
        if not self.quiet:
            await self._say_until(self.upto + _whole(self.text[self.upto:]))

    async def end(self, *, tools: bool) -> None:
        if tools and not self.quiet:
            await self._say_until(len(self.text))
            await self._send(type="reply_waits")
        self.quiet = self.quiet or tools
        if not self.length:
            await voice_times.note(self.broker.r, self.who["job_id"], written=time.time())

    async def finish(self, reply: str) -> None:
        """The reply is final: say what wasn't said yet."""
        reply = reply.lstrip()
        if not (self.upto and reply.startswith(self.text[:self.upto])):
            self.upto, self.over = 0, self.length > MOST  # nothing was said of it, or it was written anew
        self.text = reply
        await self._say_until(len(reply))
        await self._send(done=True)

    async def _say_until(self, end: int) -> None:
        if self.over:
            return
        piece, self.upto = self.text[self.upto:end], max(end, self.upto)
        cut = _SOURCES.search(piece)
        if cut:
            piece, self.over = piece[:cut.start()], True
        for text in speech.parts(piece):
            if text == self.last:  # "The code is in the chat." once is enough
                continue
            if self.length + len(text) > MOST and self.length:
                self.length, self.over = MOST + 1, True
                await self._send(text="The rest is in the chat.", **self.how)
                return
            if not self.length:
                await voice_times.note(self.broker.r, self.who["job_id"], said=time.time())
            self.length += len(text)
            self.last = text
            self.until = max(self.until, time.monotonic()) + len(text) / 11  # characters a second
            if self.intro:
                text, self.intro = f"{self.intro} {text}", ""
            await self._send(text=text, **self.how)

    async def _send(self, **data: Any) -> None:
        try:
            await self.broker.draft(self.thread_id, **{**self.who, "n": self.n, **data})
        except Exception as e:
            log.warning("couldn't send what job %s says: %s", self.who["job_id"], e)
