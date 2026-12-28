"""The reply while it's being written.

A turn's reply used to reach the chat only once it was finished. Now the text goes there as
the model writes it, as a draft, and the saved message replaces it.

Only the run that writes the reply does this: the agent you're chatting with, answering in
one run or writing up its next actions. Planning, checks, the steps and delegated work don't.

It is a draft because it may not be the reply. A model can say something and then call a tool
("Let me look at the logs"), or have its reply sent back to be fixed (the output validator in
app/runtime.py). Each model request starts the draft over, so the page shows the newest text
until the message arrives or the turn ends. A draft is never saved and nothing acts on it.

  build_agent -> watch(model, live)    streams the model's requests and hands on their text
              -> LiveReply.write       sends it, a few times a second at most
              -> Broker.draft          a short-lived log beside the conversation's events
              -> Broker.events         "reply_draft" events, for the page

A draft event: {"type": "reply_draft", "agent_id", "job_id", "at", "text", "state"}. `text`
goes at character `at` of the draft; 0 starts it over. `state`: "writing"; "tools" when the
model stopped to use a tool; "written" when it finished; "over" when the turn has ended.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from pydantic_ai.exceptions import ModelAPIError, ModelEmptyResponseError, ModelHTTPError
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    PartDeltaEvent,
    PartStartEvent,
    TextPart,
    TextPartDelta,
    ToolCallPart,
)
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.wrapper import WrapperModel
from pydantic_ai.settings import ModelSettings

log = logging.getLogger(__name__)

EVERY = 0.12  # seconds between pieces: fast enough to read along, few enough to be cheap


class LiveReply:
    """Sends the text of one turn's reply to its conversation. Never fails the run: if it
    can't send, the reply still arrives as a message."""

    def __init__(self, broker: Any, *, thread_id: str, agent_id: str, job_id: str,
                 speaker: Any = None) -> None:
        self.broker, self.thread_id = broker, thread_id
        self.speaker = speaker  # voice mode (app/spoken.py)
        self.who = {"agent_id": agent_id, "job_id": job_id}
        self.at = 0        # characters sent of this draft
        self.waiting = ""  # written, not sent yet
        self.sent_at = 0.0

    def begin(self) -> None:
        self.at, self.waiting, self.sent_at = 0, "", 0.0
        if self.speaker:
            self.speaker.begin()

    async def write(self, text: str) -> None:
        if not self.at and not self.waiting:  # a draft of blank lines (some models start with them) isn't one
            text = text.lstrip()
        self.waiting += text
        if self.speaker and text:
            await self.speaker.write(text)
        if self.waiting and time.monotonic() - self.sent_at >= EVERY:
            await self._send("writing")

    async def end(self, *, tools: bool) -> None:
        if self.at or self.waiting:
            await self._send("tools" if tools else "written")
        if self.speaker:
            await self.speaker.end(tools=tools)

    async def _send(self, state: str) -> None:
        at, text = self.at, self.waiting
        self.at, self.waiting, self.sent_at = at + len(text), "", time.monotonic()
        try:
            await self.broker.draft(self.thread_id, **self.who, at=at, text=text, state=state)
        except Exception as e:
            log.warning("couldn't send a draft of job %s's reply: %s", self.who["job_id"], e)


class LiveModel(WrapperModel):
    """Asks for each answer as a stream, and hands its text on as it comes. The run gets the
    whole answer, as from an ordinary request."""

    def __init__(self, wrapped: Any, live: LiveReply) -> None:
        super().__init__(wrapped)
        self.live = live

    async def request(self, messages: list[ModelMessage], model_settings: ModelSettings | None,
                      model_request_parameters: ModelRequestParameters) -> ModelResponse:
        self.live.begin()
        if self.live.speaker:
            await self.live.speaker.asked(self.model_name)
        tools = False
        try:
            async with self.wrapped.request_stream(messages, model_settings,
                                                   model_request_parameters) as stream:
                async for event in stream:
                    if isinstance(event, PartStartEvent):
                        if isinstance(event.part, TextPart):
                            await self.live.write(event.part.content)
                        tools = tools or isinstance(event.part, ToolCallPart)
                    elif isinstance(event, PartDeltaEvent) and isinstance(event.delta, TextPartDelta):
                        await self.live.write(event.delta.content_delta)
        except ModelEmptyResponseError:
            # Nothing came: the server doesn't stream, or the model had nothing to say, which an
            # ordinary request lets the run deal with.
            return await self.wrapped.request(messages, model_settings, model_request_parameters)
        except ModelHTTPError as e:
            # OpenAI only streams some models to accounts that verified who they are.
            if e.status_code == 400 and "stream" in str(e.body or e).lower():
                return await self.wrapped.request(messages, model_settings, model_request_parameters)
            raise
        except ModelAPIError as e:
            # An error the server put in the stream after it said 200. As an ordinary request it
            # was a 500, which the run knows how to carry on from (server_failed in app/runtime.py).
            if type(e) is ModelAPIError:
                raise ModelHTTPError(500, self.model_name, str(e)) from e
            raise
        await self.live.end(tools=tools)
        return stream.get()


def _streams(model: Any) -> bool:
    """Whether the model can stream: all can but a scripted one without a stream function."""
    while isinstance(model, WrapperModel):
        model = model.wrapped
    return getattr(model, "stream_function", True) is not None


def watch(model: Any, live: LiveReply | None) -> Any:
    """`model` with its text sent to `live`, any provider slot kept outside (see speed.timed)."""
    from .slots import SlotLimitedModel

    if live is None or not _streams(model):
        return model
    if isinstance(model, SlotLimitedModel):
        return model.around(LiveModel(model.wrapped, live))
    return LiveModel(model, live)


def newest(events: list[dict]) -> list[dict]:
    """The drafts being written, whole, from the log of their pieces: for a page that opens or
    comes back part way."""
    drafts: dict[str, dict] = {}
    for e in events:
        if e.get("type", "reply_draft") != "reply_draft":  # what was said (app/spoken.py) isn't said again
            continue
        job, was = e["job_id"], drafts.get(e["job_id"])
        if e["state"] == "over":
            drafts.pop(job, None)
        elif not e["at"] or was is None:
            drafts[job] = {**e, "at": 0}
        else:
            drafts[job] = {**e, "at": 0, "text": was["text"] + e["text"]}
    return list(drafts.values())
