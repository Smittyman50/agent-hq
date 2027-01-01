"""Live listening: what you say as text while you're still talking.

A speech server of yours with a model that listens live (`can_transcribe_live` in its list of
models) is spoken to over OpenAI's realtime WebSocket, `/v1/realtime?intent=transcription`. The
page sends the microphone's sound to `/ws/speech/listen` here (app/api/speech.py) and gets the
text back: the browser never sees the server's address or key.

* **It's an extra.** The page keeps recording too. Whatever goes wrong here ends with an `error`,
  and the page then has its recording transcribed as without live listening.
* **One person at a time** is what such a server may allow, so its connection is open only from
  the moment you start until the text is complete, and is closed at once when the page goes away.
* **Limits:** the sound that may wait here, how long one may last, and how long the page may be
  silent. Going over one is an error too: sound is never dropped without a word.
* **Nothing is kept or logged,** not at debug level either (see `_quiet` and `_NoFrames`).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import time
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect
from sqlmodel import select
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus, WebSocketException

from . import db, speech
from . import speech_servers as servers
from .models import SpeechServer
from .speech import SpeechError

log = logging.getLogger("agent_hq.live_listening")

RATES = (24_000, 16_000)
LONGEST = 330.0          # seconds one may last: the page stops recording after five minutes
WAITING = 30             # seconds of sound that may wait for the server, such as while it's connecting
NO_SOUND = 10.0          # seconds without any from the page, which sends all the time: it's gone
CONNECT = 10.0
FINISH = 15.0            # seconds the rest of the text may take once you've stopped
BUSY = 1013              # the code such a server closes with when it's listening to somebody else


class _NoFrames(logging.Filter):
    """websockets logs every message and header at debug level. uvicorn hands it this logger."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not (record.levelno <= logging.DEBUG and str(record.msg).startswith(("< ", "> ")))


_no_frames = _NoFrames()
logging.getLogger("uvicorn.error").addFilter(_no_frames)
# The connection to the speech server: a level of its own, so a debug level set for everything isn't its.
_quiet = logging.getLogger("agent_hq.live_listening.connection")
_quiet.setLevel(logging.WARNING)


class _Gone(Exception):
    """The page went away, or you cancelled."""


class _Busy(SpeechError):
    """It's listening to somebody else, which is no failure."""


class _Ours(SpeechError):
    """The page's doing or a limit here: nothing is wrong with the server."""


def models(srv: SpeechServer) -> list[str]:
    """Its models that listen live."""
    return [m["id"] for m in srv.models or [] if m.get("live")]


def chosen() -> tuple[SpeechServer | None, str]:
    """Who listens live, and with which model: (None, "") when it's off, or can't be used now."""
    cfg = speech.get_config()
    if not cfg["live_on"]:
        return None, ""
    with db.session() as s:
        srv = s.exec(select(SpeechServer).where(SpeechServer.id == cfg["live_on"])).first()
    return (srv, cfg["live_with"]) if srv and srv.enabled and cfg["live_with"] in models(srv) else (None, "")


def _key(model: str) -> str:
    """Under which it's left alone: the same model may listen to recordings, which can still work."""
    return f"{model} (live)"


async def relay(page: WebSocket, rate: int) -> None:
    """From an accepted WebSocket to the speech server and back, until the text is complete."""
    srv, model = chosen()
    why = ""
    try:
        if srv is None:
            raise _Ours("live listening is off (Settings → Voice)")
        if rate not in RATES:
            raise _Ours("the sound has to be 24000 or 16000 samples per second")
        if away := servers._left_alone(srv, "", _key(model)):
            raise _Ours(away)
        text = await _listen(page, srv, model, rate)
        await _tell(page, type="done", text=text, by=f"{model} on {srv.name}")
    except _Gone:
        return
    except SpeechError as e:
        why = str(e)
        if srv is not None and not isinstance(e, (_Busy, _Ours)):
            servers._away[srv.id, _key(model)] = (time.monotonic() + servers.AWAY, why)
            log.warning("live listening: %s", why)
    with contextlib.suppress(_Gone, RuntimeError):
        if why:
            await _tell(page, type="error", detail=why)
        await page.close()


async def _tell(page: WebSocket, **message: Any) -> None:
    try:
        await page.send_json(message)
    except (WebSocketDisconnect, RuntimeError, OSError) as e:
        raise _Gone from e


class _Sound:
    """What the page sent and the server hasn't got yet. None: you finished."""

    def __init__(self, rate: int) -> None:
        self.most = WAITING * rate * 2
        self.size = 0
        self.pieces: asyncio.Queue[bytes | None] = asyncio.Queue()

    def add(self, piece: bytes) -> None:
        if len(piece) % 2:
            raise _Ours("the sound isn't 16-bit")
        self.size += len(piece)
        if self.size > self.most:
            raise SpeechError("the speech server can't keep up with what you say")
        self.pieces.put_nowait(piece)


async def _listen(page: WebSocket, srv: SpeechServer, model: str, rate: int) -> str:
    sound = _Sound(rate)
    reading = asyncio.create_task(_from_page(page, sound))
    talking = asyncio.create_task(_with_server(page, srv, model, rate, sound))
    try:
        done, _ = await asyncio.wait({reading, talking}, timeout=LONGEST, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            raise _Ours("one recording can't be longer than five minutes")
        if talking in done:
            return talking.result()
        reading.result()       # raises: it only ends when something's wrong, or the page is gone
        raise _Gone
    finally:
        for t in (reading, talking):
            t.cancel()
        await asyncio.gather(reading, talking, return_exceptions=True)   # the server is let go before this returns


async def _from_page(page: WebSocket, sound: _Sound) -> None:
    finished = False
    while True:
        try:
            m = await asyncio.wait_for(page.receive(), None if finished else NO_SOUND)
        except TimeoutError:
            raise _Ours("no more sound came from the page") from None
        if m["type"] == "websocket.disconnect":
            raise _Gone
        if finished:
            continue
        if m.get("bytes"):
            sound.add(m["bytes"])
        elif m.get("text"):
            try:
                finished = json.loads(m["text"])["type"] == "stop"
            except (ValueError, KeyError, TypeError):
                raise _Ours("that message isn't known here") from None
            if finished:
                sound.pieces.put_nowait(None)


async def _with_server(page: WebSocket, srv: SpeechServer, model: str, rate: int, sound: _Sound) -> str:
    url = f"ws{srv.url.removeprefix('http')}/v1/realtime?intent=transcription"   # https gives wss
    try:
        async with connect(url, additional_headers=servers._headers(srv), open_timeout=CONNECT, close_timeout=2,
                           compression=None, logger=_quiet) as server:
            return await _talk(page, srv, server, model, rate, sound)
    except InvalidStatus as e:
        status = e.response.status_code
        raise SpeechError({401: f"{srv.name} wants an API key, or another one",
                           403: f"{srv.name} doesn't let this API key listen",
                           404: f"{srv.name} can't listen live: it may be too old"}
                          .get(status, f"{srv.name} refused to listen live ({status})")) from e
    except TimeoutError as e:
        raise SpeechError(f"{srv.name} didn't answer in time") from e
    except ConnectionClosed as e:
        raise _closed(srv, e.rcvd.code if e.rcvd else None) from e
    except (OSError, WebSocketException) as e:
        raise SpeechError(f"can't reach {srv.name}: {e.__class__.__name__}") from e


def _closed(srv: SpeechServer, code: int | None) -> SpeechError:
    if code == BUSY:
        return _Busy(f"{srv.name} is listening to somebody else")
    return SpeechError(f"{srv.name} stopped listening")


async def _talk(page: WebSocket, srv: SpeechServer, server: ClientConnection, model: str, rate: int,
                sound: _Sound) -> str:
    stopped = asyncio.Event()
    try:
        async with asyncio.timeout(None) as limit:

            async def send() -> None:
                await server.send(json.dumps({"type": "session.update", "session": {"type": "transcription", "audio": {
                    "input": {"format": {"type": "audio/pcm", "rate": rate}, "transcription": {"model": model},
                              "turn_detection": None}}}}))
                while (piece := await sound.pieces.get()) is not None:
                    await server.send(json.dumps({"type": "input_audio_buffer.append", "audio": base64.b64encode(piece).decode()}))
                    sound.size -= len(piece)
                stopped.set()
                limit.reschedule(asyncio.get_running_loop().time() + FINISH)
                await server.send(json.dumps({"type": "input_audio_buffer.commit"}))

            sending = asyncio.create_task(send())
            try:
                return await _text(page, srv, server, stopped)
            finally:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)   # a closed connection shows in _text
    except TimeoutError:
        raise SpeechError(f"{srv.name} took too long to finish the text") from None


async def _text(page: WebSocket, srv: SpeechServer, server: ClientConnection, stopped: asyncio.Event) -> str:
    """Pass on the text as it comes; the whole of it once you've stopped."""
    async for raw in server:
        try:
            event = json.loads(raw)
            kind = str(event["type"])
            if kind == "conversation.item.input_audio_transcription.delta":
                if delta := str(event["delta"]):
                    await _tell(page, type="text", text=delta)
            elif kind == "conversation.item.input_audio_transcription.completed":
                text = str(event["transcript"])
                if not stopped.is_set():
                    raise SpeechError(f"{srv.name} stopped listening before you did")
                return text
            elif kind == "error":
                why = str((event.get("error") or {}).get("message") or "it gave no reason")[:300]
                with contextlib.suppress(TimeoutError):   # it closes now, and the code says whether it was busy
                    await asyncio.wait_for(server.wait_closed(), 2)
                raise (_Busy if server.close_code == BUSY else SpeechError)(f"{srv.name} couldn't listen: {why}")
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise SpeechError(f"{srv.name}'s answer isn't readable") from e
    raise _closed(srv, server.close_code)
