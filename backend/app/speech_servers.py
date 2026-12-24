"""Speech servers: voices from a speech server of your own, cloned ones included.

Settings -> Voice -> Speech servers takes the address of a server with OpenAI-style speech
endpoints, such as qwentts.cpp's tts-server (Qwen3-TTS). Its voices join the stock ones wherever
a voice is chosen, as "<server id>:<voice name>".

* **Looked at** every AHQ_SPEECH_CHECK_INTERVAL seconds: whether it answers, its voices.
* **Streamed:** speech is asked for as raw PCM and passed on as it's made (`stream`), so sound
  starts before the sentence is finished. A server that's away, or fails before the first sound,
  is stood in for by the stock voice of the speech service (app/speech.py).
* **Voice library:** a voice made from a recording of a person, who has to have agreed: who, when
  and which user confirmed it is kept (SpeechVoice). The recording goes to the server. One that
  says it saves its voices (`"saved": true` in its list, tts-server --voices-dir) keeps the only
  copy. For any other, Agent HQ keeps one and adds the voice again when the server has lost it.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import subprocess
import sys
import time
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
FIRST_SOUND = 30.0           # seconds a server may take before the stock voice stands in
AWAY = 30.0                  # seconds one that failed is left alone, so a reply doesn't wait for it at every part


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
    """What a server says about itself: {voices, model, saves, clones}. SpeechError if it can't be used."""
    r = await _call(srv, "GET", "/v1/audio/voices")
    if r.status_code in (401, 403):
        raise SpeechError(f"{srv.name} wants an API key, or another one")
    if r.status_code != 200:
        raise SpeechError(f"{srv.name} has no list of voices ({r.status_code}): is it a speech server?")
    try:
        body = r.json()
        rows = body["voices"]
        names = list(dict.fromkeys(str(v if isinstance(v, str) else v.get("name") or v.get("id") or "") for v in rows))
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        raise SpeechError(f"{srv.name}'s list of voices isn't readable: is it a speech server?") from e
    # tts-server tells what kind each voice is; one with no voices yet is given the benefit of the doubt.
    clones = "saved" in body or not rows or any(isinstance(v, dict) and "kind" in v for v in rows)
    model = ""
    r = await _call(srv, "GET", "/v1/models")
    if r.status_code == 200:
        try:
            model = str(r.json()["data"][0]["id"])
        except (ValueError, KeyError, TypeError, IndexError):
            pass
    return {"voices": [n for n in names if n and len(n) <= 100], "model": model,
            "saves": body.get("saved") is True, "clones": clones}


# --------------------------------------------------------------------------- looking after them


async def _add(srv: SpeechServer, name: str, transcript: str, wav: bytes) -> None:
    r = await _call(srv, "POST", "/v1/audio/voices", 120, json={
        "name": name, "ref_text": transcript, "wav_b64": base64.b64encode(wav).decode()})
    if r.status_code >= 400:
        raise SpeechError(f"{srv.name} didn't take the voice: {_why(r)}")


# One change to a server's voices at a time: a look must not put back one that's being deleted.
_locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_away: dict[str, float] = {}   # server id -> until when it's taken to be away (time.monotonic)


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
    error, seen, handed = "", None, []
    try:
        seen = await look(srv)
        for v in kept:
            # Lost in a restart, or now on a server that saves them: give it the recording.
            if v.name not in seen["voices"] or seen["saves"]:
                await _add(srv, v.name, v.transcript, v.recording or b"")
                log.info("speech server %s: added the voice %s again", srv.name, v.name)
                if v.name not in seen["voices"]:
                    seen["voices"].append(v.name)
                if seen["saves"]:
                    handed.append(v.id)
    except SpeechError as e:
        error = str(e)
    if seen:
        _away.pop(server_id, None)
    else:
        _away[server_id] = time.monotonic() + settings.speech_check_interval + AWAY   # until the next look
    with db.session() as s:
        row = s.get(SpeechServer, server_id)
        if row is None:
            return
        if seen:
            row.voices, row.model = seen["voices"], seen["model"]
            row.saves_voices, row.clones = seen["saves"], seen["clones"]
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
    return srv if srv and srv.enabled and at[1] in (srv.voices or []) else None


def pick(wanted: str | None) -> str:
    """This voice if it can speak now, else the default, else a stock one. Never another server's
    voice: a person's voice speaks only for the agents it was chosen for."""
    for v in (wanted, speech.get_config()["voice"]):
        if v and split(v) and _usable(v):
            return v
        if v and not split(v) and speech.is_up() and speech.has_voice(v):
            return v
    return speech.stock_voice()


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


async def _from_server(srv: SpeechServer, name: str, text: str) -> AsyncIterator[bytes]:
    body = {"model": srv.model or "tts", "voice": name, "input": text, "response_format": "pcm"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(FIRST_SOUND, connect=4)) as c:
        async with c.stream("POST", f"{srv.url}/v1/audio/speech", json=body, headers=_headers(srv)) as r:
            if r.status_code != 200:
                await r.aread()
                raise SpeechError(f"{srv.name} couldn't speak: {_why(r)}")
            async for piece in _pcm(r):
                yield piece


async def _from_stock(text: str, voice: str) -> AsyncIterator[bytes]:
    audio = await speech.say(text, voice, "pcm")
    for i in range(0, len(audio) // 2 * 2, CHUNK * 2):
        yield audio[i:i + CHUNK * 2]


async def stream(text: str, voice: str | None) -> tuple[AsyncIterator[bytes], str]:
    """Text as PCM (RATE, 16-bit mono) as it's made, and the voice that says it. The first piece is
    waited for here, so what goes wrong before any sound is a stand-in or an error, not a cut-off."""
    text = text.strip()[:speech.MAX_SAY]
    if not text:
        raise SpeechError("there's nothing to say")
    chosen = pick(voice)
    problem = ""
    srv = _usable(chosen)
    if srv is not None and _away.get(srv.id, 0) > time.monotonic() and speech.is_up():
        problem = f"{srv.name} is away"
    elif srv is not None:
        source = _from_server(srv, split(chosen)[1], text)  # type: ignore[index]
        try:
            return _with_first(await anext(source), source), chosen
        except StopAsyncIteration:
            problem = f"{srv.name} answered without any sound"
        except httpx.TimeoutException:
            problem = f"{srv.name} took longer than {FIRST_SOUND:g} seconds"
        except httpx.HTTPError as e:
            problem = f"can't reach {srv.name}: {e.__class__.__name__}"
        except SpeechError as e:
            problem = str(e)
        await source.aclose()
        _away[srv.id] = time.monotonic() + AWAY
        log.warning("speech: %s; using a stock voice", problem)
        if not speech.is_up():
            raise SpeechError(problem)
    if problem:
        chosen = speech.stock_voice()
    if not speech.is_up():
        raise SpeechError("the voice it should use isn't available now, and there's no speech service to stand in "
                          "(Settings → Voice)")
    source = _from_stock(text, chosen)
    return _with_first(await anext(source), source), chosen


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


# --------------------------------------------------------------------------- the voice library


def _prepare(data: bytes) -> tuple[dict, bytes]:
    try:
        r = subprocess.run([sys.executable, "-P", str(PROGRAM)], input=data, capture_output=True, timeout=60)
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


async def check_recording(data: bytes) -> dict[str, Any]:
    """How good a recording is, and what's said in it (when the speech service can listen)."""
    got, wav = await asyncio.to_thread(_prepare, data)
    transcript = ""
    if speech.is_up():
        try:
            transcript = await speech.transcribe(wav, "recording.wav", "audio/wav", speech.names_hint())
        except SpeechError as e:
            log.warning("couldn't transcribe a recording: %s", e)
    return {**got, "transcript": transcript}


def check_name(name: str) -> str:
    """The name as typed, tidied up. The server gets it in lowercase: tts-server knows no other."""
    name = " ".join(name.split())
    if not NAME.match(name.lower()):
        raise ValueError("a voice's name has letters, digits, spaces and . - _ (64 at most), and starts with a letter or digit")
    return name


async def add_voice(server_id: str, name: str, person: str, transcript: str, data: bytes, confirmed_by: str) -> None:
    """Make a voice from a recording. The person's permission has been confirmed by then."""
    with db.session() as s:
        srv = s.get(SpeechServer, server_id)
    if srv is None:
        raise LookupError("that speech server no longer exists")
    got, wav = await asyncio.to_thread(_prepare, data)
    async with _locks[server_id]:
        await _new_voice(srv, name, person, " ".join(transcript.split()), wav, got["seconds"], confirmed_by)
        await _refresh(server_id)


async def _new_voice(srv: SpeechServer, title: str, person: str, transcript: str, wav: bytes, seconds: float,
                     confirmed_by: str) -> None:
    name = title.lower()
    seen = await look(srv)
    if not seen["clones"]:
        raise SpeechError(f"{srv.name} can't make voices from recordings")
    if name in seen["voices"]:
        raise FileExistsError(f"{srv.name} already has a voice called {title}")
    await _add(srv, name, transcript, wav)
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


async def _drop(srv: SpeechServer | None, v: SpeechVoice) -> None:
    if srv is not None:
        r = await _call(srv, "DELETE", f"/v1/audio/voices/{quote(v.name, safe='')}")
        if r.status_code >= 400 and r.status_code != 404:
            raise SpeechError(f"{srv.name} couldn't delete it: {_why(r)}")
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
            rows.append({"id": f"{srv.id}:{name}", "name": _shown(name, v[8], v[3]) if v else name, "here": name in have,
                         "agents": sorted(a for a, x in used if x == f"{srv.id}:{name}"),
                         "library": v and {"id": v[0], "person": v[3], "seconds": v[4], "confirmed_at": speech.utc(v[5]),
                                           "confirmed_by": v[6], "copy_here": bool(v[7])}})
        out.append({"id": srv.id, "name": srv.name, "url": srv.url, "has_key": bool(srv.api_key), "enabled": srv.enabled,
                    "error": srv.error, "checked_at": speech.utc(srv.checked_at), "model": srv.model,
                    "saves_voices": srv.saves_voices, "clones": srv.clones, "voices": rows})
    return out


async def try_out(srv: SpeechServer) -> dict[str, Any]:
    """Look at a server that isn't saved yet, with how soon it speaks when it has a voice."""
    seen = await look(srv)
    if seen["voices"]:
        srv.model = seen["model"]
        started = time.monotonic()
        source = _from_server(srv, seen["voices"][0], "This is a test.")
        try:
            await anext(source)
            seen["first_sound_ms"] = round((time.monotonic() - started) * 1000)
        except StopAsyncIteration:
            raise SpeechError(f"{srv.name} answered without any sound") from None
        except httpx.HTTPError as e:
            raise SpeechError(f"{srv.name} didn't speak: {e.__class__.__name__}") from e
        finally:
            await source.aclose()
    return seen
