"""Speech servers: voices from a speech server of your own, cloned ones included, and listening.

Settings -> Voice -> Speech servers takes the address of a server with OpenAI-style speech
endpoints, such as qwentts.cpp's tts-server (Qwen3-TTS). Its voices join the stock ones wherever
a voice is chosen, as "<server id>:<voice name>".

* **Looked at** every AHQ_SPEECH_CHECK_INTERVAL seconds: whether it answers, its voices.
* **Several models:** a server may have more than one and say which of them speak each voice
  (`models` and `default_model` in its list of voices). An agent can then choose between those;
  with no choice, the request names none and the server uses the voice's own.
* **Streamed:** speech is asked for as raw PCM and passed on as it's made (`stream`), so sound
  starts before the sentence is finished. A server that's away, or fails before the first sound,
  is stood in for by the stock voice of the built-in speech server (app/speech.py). One model's trouble
  leaves the others alone, and a request it refuses (400, 404) sets nothing aside.
* **Listening:** one that says a model of its turns speech into text (`can_transcribe`), or for
  which you typed one in, can listen in place of the built-in server (`hear`), which stands in
  when it's away. One that listens live (`can_transcribe_live`) is in app/live_listening.py.
* **Voice library:** a voice made from a recording of a person, who has to have agreed: who, when
  and which user confirmed it is kept (SpeechVoice). The recording goes to the server. One that
  says it saves its voices (`"saved": true` in its list, tts-server --voices-dir) keeps the only
  copy. For any other, Agent HQ keeps one and adds the voice again when the server has lost it.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import re
import subprocess
import sys
import time
import wave
from collections import defaultdict
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from sqlmodel import select

from . import db, speech
from .config import settings
from .models import AgentDef, SpeechServer, SpeechVoice
from .speech import SpeechError

log = logging.getLogger("agent_hq.speech_servers")

PROGRAM = Path(__file__).with_name("recording_file.py")
RATE = 24_000                # of the PCM passed on: 16-bit little-endian mono
CHUNK = 4800                 # 0.1 s
NAME = re.compile(r"^[a-z0-9](?:[a-z0-9 ._-]{0,62}[a-z0-9_-])?$")   # what tts-server takes as a file name
MAX_RECORDING = 25 * 1024 * 1024
LONGEST, LONGEST_EVER = 30.0, 300.0   # seconds of a recording: for a model that doesn't say, and whatever one says
FIRST_SOUND = 30.0           # seconds a server may take before the stock voice stands in
AWAY = 30.0                  # seconds one that failed is left alone, so a reply doesn't wait for it at every part


class Refused(SpeechError):
    """What a server answered instead of sound."""

    def __init__(self, why: str, status: int, after: float | None = None) -> None:
        super().__init__(why)
        self.status, self.after = status, after   # after: the seconds it wants to be left alone


def client(timeout: float = 15) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=4))


def _headers(srv: SpeechServer) -> dict[str, str]:
    return {"Authorization": f"Bearer {srv.api_key}"} if srv.api_key else {}


def check_url(url: str) -> str:
    """The address as kept: no /v1 and no slash at the end. ValueError if it isn't one."""
    url = url.strip().rstrip("/").removesuffix("/v1").rstrip("/")
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname or u.query or u.fragment:
        raise ValueError("use an address like http://speech.example.com:8880")
    return url


async def _call(srv: SpeechServer, method: str, path: str, timeout: float = 15, **kw: Any) -> httpx.Response:
    try:
        async with client(timeout) as c:
            return await c.request(method, f"{srv.url}{path}", headers=_headers(srv), **kw)
    except httpx.TimeoutException as e:
        raise SpeechError(f"{srv.name} didn't answer in time") from e
    except httpx.HTTPError as e:
        raise SpeechError(f"can't reach {srv.name} at {srv.url}: {e.__class__.__name__}") from e


def _why(r: httpx.Response) -> str:
    try:
        body = r.json()
        err = body.get("error") or body.get("detail")
        text = err.get("message") if isinstance(err, dict) else err
    except (ValueError, AttributeError):
        text = None
    return str(text or r.text or f"status {r.status_code}")[:300]


async def look(srv: SpeechServer) -> dict[str, Any]:
    """What a server says about itself: {voices, model, models, voice_models, saves, clones}.
    SpeechError if it can't be used."""
    r = await _call(srv, "GET", "/v1/audio/voices")
    if r.status_code in (401, 403):
        raise SpeechError(f"{srv.name} wants an API key, or another one")
    mute = r.status_code in (404, 405, 501)   # it may only listen
    if r.status_code != 200 and not mute:
        raise SpeechError(f"{srv.name} has no list of voices ({r.status_code}): is it a speech server?")
    try:
        body = {"voices": []} if mute else r.json()
        rows = body["voices"]
        names = list(dict.fromkeys(str(v if isinstance(v, str) else v.get("name") or v.get("id") or "") for v in rows))
        voice_models = {str(v.get("name") or v.get("id")): _speakers(v) for v in rows
                        if isinstance(v, dict) and isinstance(v.get("models"), list)}
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise SpeechError(f"{srv.name}'s list of voices isn't readable: is it a speech server?") from e
    # tts-server tells what kind each voice is; one with no voices yet is given the benefit of the doubt.
    clones = not mute and ("saved" in body or not rows or any(isinstance(v, dict) and "kind" in v for v in rows))
    models: list[dict[str, Any]] = []
    r = await _call(srv, "GET", "/v1/models")
    if r.status_code == 200:
        try:
            models = [{"id": str(m["id"]), "default": m.get("default") is True, "loaded": _flag(m.get("loaded")),
                       "clones": _flag(m.get("can_clone")), "seconds": _seconds(m.get("max_reference_seconds")),
                       "text": _flag(m.get("needs_transcript")), "listens": _listens(m), **_live(m)} for m in r.json()["data"] if m.get("id")]
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    if mute and not srv.listen_model and not any(m["listens"] or m.get("live") for m in models):
        raise SpeechError(f"{srv.name} has no list of voices, and doesn't say that it can listen: is it a speech "
                          "server? If it turns speech into text, type in the model that does")
    speaking = _speaking(models)
    if speaking and not any(m["default"] for m in speaking):
        speaking[0]["default"] = True
    if any(m["clones"] is not None for m in speaking):
        clones = any(m["clones"] for m in speaking)
    return {"voices": [n for n in names if n and len(n) <= 100], "models": models, "voice_models": voice_models,
            "model": next((m["id"] for m in speaking if m["default"]), ""),
            "saves": body.get("saved") is True, "clones": clones}


def _flag(x: Any) -> bool | None:
    return x if isinstance(x, bool) else None


def _listens(m: dict[str, Any]) -> bool | None:
    """Whether a model turns speech into text: `can_transcribe`, or Speaches' `task`."""
    return True if m.get("task") == "automatic-speech-recognition" else _flag(m.get("can_transcribe"))


def _live(m: dict[str, Any]) -> dict[str, bool]:
    """Whether it gives the text while you talk, on a server that says so (app/live_listening.py)."""
    live = _flag(m.get("can_transcribe_live"))
    return {} if live is None else {"live": live}


def _speaking(models: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """The models that aren't there only to listen."""
    return [m for m in models or [] if not (m.get("listens") or m.get("live")) or m.get("clones")]


def listeners(srv: SpeechServer) -> list[str]:
    """Its models that turn speech into text."""
    ids = [m["id"] for m in srv.models or [] if m.get("listens")]
    return [*ids, *([srv.listen_model] if srv.listen_model and srv.listen_model not in ids else [])]


def _seconds(x: Any) -> float | None:
    return min(float(x), LONGEST_EVER) if isinstance(x, int | float) and not isinstance(x, bool) and x > 0 else None


def _speakers(voice: dict[str, Any]) -> dict[str, Any]:
    ids = [str(m) for m in voice["models"] if m]
    own = str(voice.get("default_model") or "")
    return {"models": ids, "default": own if own in ids else (ids[0] if ids else "")}


def take_note(srv: SpeechServer, seen: dict[str, Any]) -> None:
    """Put what look() found on the server's row."""
    srv.voices, srv.model, srv.models = seen["voices"], seen["model"], seen["models"]
    srv.voice_models, srv.saves_voices, srv.clones = seen["voice_models"], seen["saves"], seen["clones"]


def tells(srv: SpeechServer) -> bool:
    """Whether it says what each of its models can do, and so which can use a recording."""
    return any(m.get("clones") is not None for m in _speaking(srv.models))


def choices(srv: SpeechServer) -> list[dict[str, Any]]:
    """Which models a new voice can be made for, and the recording that takes: [{model, models,
    seconds, needs_text}]. First all of them (model ""), then each that alone takes a longer
    recording, or one without its text. A model that doesn't say takes LONGEST, with the text."""
    able = [m for m in _speaking(srv.models) if m.get("clones") is not False]

    def takes(model: str, ms: list[dict[str, Any]]) -> dict[str, Any]:
        return {"model": model, "models": [m["id"] for m in ms],
                "seconds": min((m.get("seconds") or LONGEST for m in ms), default=LONGEST),
                "needs_text": not ms or any(m.get("text") is not False for m in ms)}

    every = takes("", able)
    alone = [takes(m["id"], [m]) for m in able] if len(able) > 1 else []
    return [every, *(c for c in alone if c["seconds"] > every["seconds"] or c["needs_text"] < every["needs_text"])]


def choice(srv: SpeechServer, model: str) -> dict[str, Any]:
    for c in choices(srv):
        if c["model"] == model:
            return c
    raise ValueError(f"{srv.name} can't make a voice for only {model}")


def _speaks(srv: SpeechServer, name: str) -> dict[str, Any] | None:
    """{models, default} of a voice; None on a server that doesn't say."""
    return (srv.voice_models or {}).get(name)


# --------------------------------------------------------------------------- looking after them


async def _add(srv: SpeechServer, name: str, transcript: str, wav: bytes, model: str = "") -> None:
    r = await _call(srv, "POST", "/v1/audio/voices", 120, json={
        "name": name, **({"ref_text": transcript} if transcript else {}),
        **({"default_model": model} if model else {}), "wav_b64": base64.b64encode(wav).decode()})
    if r.status_code >= 400:
        raise SpeechError(f"{srv.name} didn't take the voice: {_why(r)}")


# One change to a server's voices at a time: a look must not put back one that's being deleted.
_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
# (server id, model) -> until when it's left alone (time.monotonic), and why. Model "": all of the server.
_away: dict[tuple[str, str], tuple[float, str]] = {}


def _own(srv: SpeechServer, name: str, model: str) -> str:
    """The model that speaks this voice, as far as known."""
    return model or (_speaks(srv, name) or {}).get("default", "")


def _left_alone(srv: SpeechServer, name: str, model: str) -> str:
    """Why this voice's server or model isn't asked now, or ''."""
    for key in ((srv.id, ""), (srv.id, _own(srv, name, model))):
        until, why = _away.get(key, (0.0, ""))
        if until > time.monotonic():
            return why
    return ""


def _leave_alone(srv: SpeechServer, name: str, model: str, why: str, e: Exception | None) -> None:
    """After a failure before any sound: how much of the server to leave alone, and for how long."""
    status = e.status if isinstance(e, Refused) else 0
    if status == 404:  # what's known of it is out of date
        speech._background(refresh(srv.id))
    if 400 <= status < 500 and status not in (401, 403, 408, 429):
        return  # this request was wrong, not the server
    whole = status in (401, 403) or isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
    after = e.after if isinstance(e, Refused) and e.after else AWAY
    _away[srv.id, "" if whole else _own(srv, name, model)] = (time.monotonic() + after, why)


async def refresh(server_id: str) -> None:
    """Look at one server, put back voices it lost, and record how it is."""
    async with _locks[server_id]:
        await _refresh(server_id)


async def _refresh(server_id: str) -> None:
    with db.session() as s:
        srv = s.get(SpeechServer, server_id)
        kept = s.exec(select(SpeechVoice).where(SpeechVoice.server_id == server_id,
                                                SpeechVoice.recording.is_not(None))).all()  # type: ignore[union-attr]
    if srv is None or not srv.enabled:
        return
    error, seen, handed, added = "", None, [], False
    try:
        seen = await look(srv)
        for v in kept:
            # Lost in a restart, or now on a server that saves them: give it the recording.
            if v.name not in seen["voices"] or seen["saves"]:
                await _add(srv, v.name, v.transcript, v.recording or b"")
                log.info("speech server %s: added the voice %s again", srv.name, v.name)
                added = True
                if seen["saves"]:
                    handed.append(v.id)
        if added:
            seen = await look(srv)
    except SpeechError as e:
        error = str(e)
    if seen:
        _away.pop((server_id, ""), None)
    else:  # until the next look
        _away[server_id, ""] = (time.monotonic() + settings.speech_check_interval + AWAY, f"{srv.name} is away")
    with db.session() as s:
        row = s.get(SpeechServer, server_id)
        if row is None:
            return
        if seen:
            take_note(row, seen)
        row.error, row.checked_at = error, speech.now()
        for vid in handed:
            v = s.get(SpeechVoice, vid)
            if v is not None:
                v.recording = None
                s.add(v)
        s.add(row)
        s.commit()


async def loop() -> None:
    await asyncio.sleep(8)
    while True:
        try:
            with db.session() as s:
                ids = s.exec(select(SpeechServer.id).where(SpeechServer.enabled == True)).all()  # noqa: E712
            await asyncio.gather(*(refresh(i) for i in ids))
        except Exception as e:  # never let this loop die
            log.warning("speech servers: %s", e)
        await asyncio.sleep(max(5.0, settings.speech_check_interval))


# --------------------------------------------------------------------------- choosing a voice


def split(voice: str | None) -> tuple[str, str] | None:
    """(server id, name) for a server's voice, None for a stock one."""
    sid, sep, name = (voice or "").partition(":")
    return (sid, name) if sep and sid and name else None


def _usable(voice: str) -> SpeechServer | None:
    """The server of this voice, if it's on and (as far as known) has it."""
    at = split(voice)
    if at is None:
        return None
    with db.session() as s:
        srv = s.get(SpeechServer, at[0])
    if not (srv and srv.enabled and at[1] in (srv.voices or [])):
        return None
    can = _speaks(srv, at[1])
    return srv if can is None or can["models"] else None


def choose(voice: str | None, model: str | None = "") -> tuple[str, str]:
    """This voice if it can speak now, else the default, else a stock one; and the model to speak it
    with, "" for the voice's own (also when it no longer has the one asked for). Never another
    server's voice: a person's voice speaks only for the agents it was chosen for."""
    cfg = speech.get_config()
    for v, m in ((voice, model), (cfg["voice"], cfg["voice_model"])):
        if v and split(v) and (srv := _usable(v)):
            can = _speaks(srv, split(v)[1])  # type: ignore[index]
            return v, m if m and can and m in can["models"] else ""
        if v and not split(v) and speech.is_up() and speech.has_voice(v):
            return v, ""
    return speech.stock_voice(), ""


def spoken_by(voice: str, model: str = "") -> str:
    """What speaks a voice, for people: "zonos on Syrinx", or "Kokoro (built in)"."""
    srv = _usable(voice)
    if srv is None:
        return "Kokoro (built in)"
    can = _speaks(srv, split(voice)[1]) or {}  # type: ignore[index]
    return f"{model or can.get('default') or 'its model'} on {srv.name}"


def pick(wanted: str | None) -> str:
    return choose(wanted)[0]


def can_speak() -> bool:
    if speech.is_up():
        return True
    with db.session() as s:
        return any(x.voices and not x.error for x in
                   s.exec(select(SpeechServer).where(SpeechServer.enabled == True)).all())  # noqa: E712


# --------------------------------------------------------------------------- speaking


async def _pcm(response: httpx.Response) -> AsyncIterator[bytes]:
    """Whole samples only, whatever the pieces arrive as."""
    rest = b""
    async for piece in response.aiter_bytes():
        piece = rest + piece
        whole = len(piece) // 2 * 2
        rest = piece[whole:]
        if whole:
            yield piece[:whole]


async def _from_server(srv: SpeechServer, name: str, text: str, model: str = "") -> AsyncIterator[bytes]:
    body = {"voice": name, "input": text, "response_format": "pcm"}
    # No choice: a server that knows which models speak a voice picks one itself; others want a name.
    if model := model or ("" if _speaks(srv, name) else srv.model or "tts"):
        body["model"] = model
    async with httpx.AsyncClient(timeout=httpx.Timeout(FIRST_SOUND, connect=4)) as c:
        async with c.stream("POST", f"{srv.url}/v1/audio/speech", json=body, headers=_headers(srv)) as r:
            if r.status_code != 200:
                await r.aread()
                after = r.headers.get("retry-after", "")
                raise Refused(f"{srv.name} couldn't speak: {_why(r)}", r.status_code,
                              min(max(float(after), 1), 300) if after.isdecimal() else None)
            async for piece in _pcm(r):
                yield piece


async def _from_stock(text: str, voice: str) -> AsyncIterator[bytes]:
    audio = await speech.say(text, voice, "pcm")
    for i in range(0, len(audio) // 2 * 2, CHUNK * 2):
        yield audio[i:i + CHUNK * 2]


async def stream(text: str, voice: str | None, model: str = "") -> tuple[AsyncIterator[bytes], str, str]:
    """Text as PCM (RATE, 16-bit mono) as it's made, the voice that says it, and why a stock one
    stands in ("" when none does). The first piece is waited for here, so what goes wrong before
    any sound is a stand-in or an error, not a cut-off."""
    text = text.strip()[:speech.MAX_SAY]
    if not text:
        raise SpeechError("there's nothing to say")
    chosen, model = choose(voice, model)
    problem = ""
    srv = _usable(chosen)
    name = split(chosen)[1] if srv is not None else ""  # type: ignore[index]
    if srv is not None and (why := _left_alone(srv, name, model)) and speech.is_up():
        problem = why
    elif srv is not None:
        source = _from_server(srv, name, text, model)
        failed: Exception | None = None
        try:
            return _with_first(await anext(source), source), chosen, ""
        except StopAsyncIteration:
            problem = f"{srv.name} answered without any sound"
        except httpx.TimeoutException as e:
            problem, failed = f"{srv.name} took longer than {FIRST_SOUND:g} seconds", e
        except httpx.HTTPError as e:
            problem, failed = f"can't reach {srv.name}: {e.__class__.__name__}", e
        except SpeechError as e:
            problem, failed = str(e), e
        await source.aclose()
        _leave_alone(srv, name, model, problem, failed)
        log.warning("speech: %s; using a stock voice", problem)
        if not speech.is_up():
            raise SpeechError(problem)
    if problem:
        chosen = speech.stock_voice()
    if not speech.is_up():
        raise SpeechError("the voice it should use isn't available now, and there's no built-in speech server to stand in "
                          "(Settings → Voice)")
    source = _from_stock(text, chosen)
    return _with_first(await anext(source), source), chosen, problem


async def _with_first(first: bytes, rest: AsyncIterator[bytes]) -> AsyncIterator[bytes]:
    try:
        yield first
        async for piece in rest:
            yield piece
    except (httpx.HTTPError, SpeechError) as e:  # headers are gone: end it, the page asks again
        log.warning("speech: a reply was cut off: %s", e)
        raise
    finally:
        await rest.aclose()  # type: ignore[attr-defined]  # stopped: let the server go too


# --------------------------------------------------------------------------- listening

HEAR_TIMEOUT = 120.0
_wav_only: set[str] = set()     # servers that turned down what the browser records


def listening() -> tuple[SpeechServer | None, str]:
    """Who listens, and with which model: (None, "") is the built-in server. With no choice made and
    the built-in one off, it's the first server that can."""
    cfg = speech.get_config()
    with db.session() as s:
        servers = s.exec(select(SpeechServer).where(SpeechServer.enabled == True)  # noqa: E712
                         .order_by(SpeechServer.name)).all()
    for srv in servers:
        if srv.id == cfg["listen_on"] and cfg["listen_with"] in listeners(srv):
            return srv, cfg["listen_with"]
    if not cfg["enabled"]:
        for srv in servers:
            if can := listeners(srv):
                return srv, can[0]
    return None, ""


def can_listen() -> bool:
    if speech.is_up():
        return True
    srv, _ = listening()
    return srv is not None and not srv.error


async def hear(data: bytes, name: str, mime: str, hint: str = "") -> tuple[str, str]:
    """What was said ('' when nothing was), and why the built-in server listened in place of the
    one you chose ('' when it didn't)."""
    srv, model = listening()
    why = ""
    if srv is not None:
        why = _left_alone(srv, "", model)
        if not why or not speech.is_up():
            failed: Exception
            try:
                return await _hear_there(srv, model, data, name, mime, hint), ""
            except httpx.TimeoutException as e:
                why, failed = f"{srv.name} took longer than {HEAR_TIMEOUT:g} seconds", e
            except httpx.HTTPError as e:
                why, failed = f"can't reach {srv.name}: {e.__class__.__name__}", e
            except SpeechError as e:
                why, failed = str(e), e
            _leave_alone(srv, "", model, why, failed)
            log.warning("listening: %s", why)
            if not speech.is_up():
                raise SpeechError(why)
    return await speech.transcribe(data, name, mime, hint), why


async def _hear_there(srv: SpeechServer, model: str, data: bytes, name: str, mime: str, hint: str) -> str:
    if speech.is_up():   # models make words up for silence: the built-in server can tell whether anyone spoke
        try:
            if await speech._heard_nothing({"file": (name, data, mime)}):
                return ""
        except SpeechError:
            pass
    form = {"model": model, "response_format": "json", **({"prompt": hint} if hint else {})}
    wav = mime == "audio/wav"
    async with client(HEAR_TIMEOUT) as c:
        while True:
            if srv.id in _wav_only and not wav:
                data, name, mime, wav = await asyncio.to_thread(_as_wav, data), "speech.wav", "audio/wav", True
            r = await c.post(f"{srv.url}/v1/audio/transcriptions", headers=_headers(srv), data=form,
                             files={"file": (name, data, mime)})
            if r.status_code in (400, 415, 422) and not wav:   # perhaps it reads only WAV
                _wav_only.add(srv.id)
                continue
            break
    if r.status_code != 200:
        after = r.headers.get("retry-after", "")
        raise Refused(f"{srv.name} couldn't listen: {_why(r)}", r.status_code,
                      min(max(float(after), 1), 300) if after.isdecimal() else None)
    try:
        return str(r.json()["text"]).strip()
    except (ValueError, KeyError, TypeError) as e:
        raise SpeechError(f"{srv.name}'s answer isn't a transcript") from e


def _as_wav(data: bytes) -> bytes:
    return _program(data, "wav")[1]


# --------------------------------------------------------------------------- the voice library


def _prepare(data: bytes, most: float = LONGEST, aim: float = LONGEST) -> tuple[dict, bytes]:
    return _program(data, str(most), str(aim))


def _program(data: bytes, *args: str) -> tuple[dict, bytes]:
    try:
        r = subprocess.run([sys.executable, "-P", str(PROGRAM), *args], input=data, capture_output=True, timeout=60)
    except subprocess.TimeoutExpired as e:
        raise SpeechError("the recording took too long to read") from e
    head, _, wav = r.stdout.partition(b"\n")
    try:
        got = json.loads(head)
    except ValueError as e:
        log.warning("recording_file.py failed: %s", r.stderr.decode(errors="replace")[-500:])
        raise SpeechError("the recording couldn't be read") from e
    if "error" in got:
        raise SpeechError(got["error"])
    return got, wav


async def check_recording(data: bytes, srv: SpeechServer | None = None, model: str = "") -> dict[str, Any]:
    """How good a recording is for a voice on this server (for `model` alone, or for all of them),
    and what's said in it (when something can listen). `problem`: too long for that, with
    the choices it does fit in `fits`."""
    for_ = choice(srv, model) if srv else {"seconds": LONGEST, "models": []}
    every = choices(srv) if srv else [for_]
    got, wav = await asyncio.to_thread(_prepare, data, max(c["seconds"] for c in every), for_["seconds"])
    if got["seconds"] > for_["seconds"]:
        by = [m["id"] for m in (srv.models if srv else []) or []
              if m["id"] in for_["models"] and (m.get("seconds") or LONGEST) < got["seconds"]]
        return {**got, "advice": [], "transcript": "", "fits": [c["model"] for c in every if c["seconds"] >= got["seconds"]],
                "problem": f"It's {got['seconds']:.0f} seconds long, and {' and '.join(by)} can use {for_['seconds']:g} at most."}
    transcript = ""
    if can_listen():
        try:
            transcript, _ = await hear(wav, "recording.wav", "audio/wav", speech.names_hint())
        except SpeechError as e:
            log.warning("couldn't transcribe a recording: %s", e)
    return {**got, "transcript": transcript, "problem": "", "fits": []}


def check_name(name: str) -> str:
    """The name as typed, tidied up. The server gets it in lowercase: tts-server knows no other."""
    name = " ".join(name.split())
    if not NAME.match(name.lower()):
        raise ValueError("a voice's name has letters, digits, spaces and . - _ (64 at most), and starts with a letter or digit")
    return name


async def add_voice(server_id: str, name: str, person: str, transcript: str, data: bytes, confirmed_by: str,
                    model: str = "") -> None:
    """Make a voice from a recording, for one model or for all of them (""). The person's
    permission has been confirmed by then."""
    with db.session() as s:
        srv = s.get(SpeechServer, server_id)
    if srv is None:
        raise LookupError("that speech server no longer exists")
    for_ = choice(srv, model)
    got, wav = await asyncio.to_thread(_prepare, data, for_["seconds"], for_["seconds"])
    if tells(srv) and not model:  # said, so that one it can't be made for is an error and not left out
        model = srv.model if srv.model in for_["models"] else for_["models"][0]
    async with _locks[server_id]:
        await _new_voice(srv, name, person, " ".join(transcript.split()), wav, got["seconds"], confirmed_by,
                         model if tells(srv) else "")
        await _refresh(server_id)


async def _new_voice(srv: SpeechServer, title: str, person: str, transcript: str, wav: bytes, seconds: float,
                     confirmed_by: str, model: str) -> None:
    name = title.lower()
    seen = await look(srv)
    if not seen["clones"]:
        raise SpeechError(f"{srv.name} can't make voices from recordings")
    if name in seen["voices"]:
        raise FileExistsError(f"{srv.name} already has a voice called {title}")
    await _add(srv, name, transcript, wav, model)
    with db.session() as s:
        for old in s.exec(select(SpeechVoice).where(SpeechVoice.server_id == srv.id, SpeechVoice.name == name)).all():
            s.delete(old)  # the server had lost it
        s.flush()
        row = SpeechVoice(server_id=srv.id, name=name, title=title, person=" ".join(person.split()), transcript=transcript,
                          seconds=seconds, confirmed_by=confirmed_by, recording=None if seen["saves"] else wav)
        s.add(row)
        s.commit()


async def delete_voice(voice_id: str) -> None:
    """Delete a voice and its recording, on the server first: it's not gone while that fails."""
    with db.session() as s:
        v = s.get(SpeechVoice, voice_id)
        srv = s.get(SpeechServer, v.server_id) if v else None
    if v is None:
        raise LookupError("no such voice")
    async with _locks[v.server_id]:
        await _drop(srv, v)
        if srv is not None:
            await _refresh(srv.id)


async def delete_server_voice(server_id: str, name: str) -> None:
    """Delete a voice of a server's by its name: also one that wasn't made in Agent HQ."""
    with db.session() as s:
        srv = s.get(SpeechServer, server_id)
        v = s.exec(select(SpeechVoice).where(SpeechVoice.server_id == server_id, SpeechVoice.name == name)).first()
    if srv is None:
        raise LookupError("no such speech server")
    if v is not None:
        return await delete_voice(v.id)
    if name not in (srv.voices or []):
        raise LookupError(f"{srv.name} has no voice called {name}")
    async with _locks[server_id]:
        await _delete_there(srv, name)
        await _refresh(server_id)


async def _delete_there(srv: SpeechServer, name: str) -> None:
    r = await _call(srv, "DELETE", f"/v1/audio/voices/{quote(name, safe='')}")
    if r.status_code in (401, 403):
        raise SpeechError(f"{srv.name} doesn't let this API key delete voices")
    if r.status_code >= 400 and r.status_code != 404:
        raise SpeechError(f"{srv.name} couldn't delete it: {_why(r)}")


async def _drop(srv: SpeechServer | None, v: SpeechVoice) -> None:
    if srv is not None:
        await _delete_there(srv, v.name)
    with db.session() as s:
        row = s.get(SpeechVoice, v.id)
        if row is not None:
            s.delete(row)
            s.commit()


def _shown(name: str, title: str, person: str) -> str:
    """The name as typed. One from before that was kept is spelled as in the person's name, if it's there."""
    if not title and (m := re.search(rf"(?<!\w){re.escape(name)}(?!\w)", person, re.IGNORECASE)):
        title = m[0]
    return title or name


def view() -> list[dict[str, Any]]:
    """Every server with its voices, for the page. Never the recordings or the key."""
    with db.session() as s:
        servers = s.exec(select(SpeechServer).order_by(SpeechServer.name)).all()
        library = s.exec(select(SpeechVoice.id, SpeechVoice.server_id, SpeechVoice.name, SpeechVoice.person,
                                SpeechVoice.seconds, SpeechVoice.confirmed_at, SpeechVoice.confirmed_by,
                                SpeechVoice.recording.is_not(None), SpeechVoice.title)).all()  # type: ignore[union-attr]
        used = s.exec(select(AgentDef.name, AgentDef.voice).where(AgentDef.voice != "",
                                                                  AgentDef.is_subagent == False)).all()  # noqa: E712
    out = []
    for srv in servers:
        mine = {v[2]: v for v in library if v[1] == srv.id}
        have = srv.voices or []
        rows = []
        for name in [*have, *(n for n in mine if n not in have)]:
            v = mine.get(name)
            can = _speaks(srv, name) or {"models": [], "default": ""}
            rows.append({"id": f"{srv.id}:{name}", "name": _shown(name, v[8], v[3]) if v else name, "here": name in have,
                         "models": can["models"], "default_model": can["default"],
                         "agents": sorted(a for a, x in used if x == f"{srv.id}:{name}"),
                         "library": v and {"id": v[0], "person": v[3], "seconds": v[4], "confirmed_at": speech.utc(v[5]),
                                           "confirmed_by": v[6], "copy_here": bool(v[7])}})
        out.append({"id": srv.id, "name": srv.name, "url": srv.url, "has_key": bool(srv.api_key), "enabled": srv.enabled,
                    "error": srv.error, "checked_at": speech.utc(srv.checked_at), "model": srv.model, "models": srv.models or [],
                    "tells_models": tells(srv), "listen_model": srv.listen_model, "listens_with": listeners(srv),
                    "listens_live": [m["id"] for m in srv.models or [] if m.get("live")],
                    "recording_for": choices(srv),
                    "saves_voices": srv.saves_voices, "clones": srv.clones, "voices": rows})
    return out


async def try_out(srv: SpeechServer) -> dict[str, Any]:
    """Look at a server that isn't saved yet, with how soon it speaks when it has a voice."""
    seen = await look(srv)
    take_note(srv, seen)
    loaded = {m["id"] for m in seen["models"] if m["loaded"]}
    able = [n for n in seen["voices"] if (can := _speaks(srv, n)) is None or can["models"]]
    able.sort(key=lambda n: _own(srv, n, "") not in loaded)   # one whose model needn't be loaded first
    if able:
        started = time.monotonic()
        source = _from_server(srv, able[0], "This is a test.")
        try:
            await anext(source)
            seen["first_sound_ms"] = round((time.monotonic() - started) * 1000)
        except StopAsyncIteration:
            raise SpeechError(f"{srv.name} answered without any sound") from None
        except httpx.HTTPError as e:
            raise SpeechError(f"{srv.name} didn't speak: {e.__class__.__name__}") from e
        finally:
            await source.aclose()
    if srv.listen_model:   # typed in: see that it's right
        quiet = io.BytesIO()
        with wave.open(quiet, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16_000)
            w.writeframes(bytes(2 * 16_000))
        r = await _call(srv, "POST", "/v1/audio/transcriptions", HEAR_TIMEOUT,
                        data={"model": srv.listen_model, "response_format": "json"},
                        files={"file": ("quiet.wav", quiet.getvalue(), "audio/wav")})
        if r.status_code != 200:
            raise SpeechError(f"{srv.name} couldn't listen with {srv.listen_model}: {_why(r)}")
    return seen
