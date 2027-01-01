"""Settings -> Voice, and the chat's microphone and speaker buttons (app/speech.py)."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, WebSocket
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlmodel import select

from .. import live_listening as live
from .. import resources as rs
from .. import speech as sp
from .. import speech_servers as servers
from .. import voice_times
from ..db import session
from ..models import AgentDef, Job, Message, Role, SpeechServer, SpeechVoice

router = APIRouter(prefix="/api/speech", tags=["speech"])
sockets = APIRouter(tags=["speech"])


class DeployIn(BaseModel):
    listen_model: str = sp.CONFIG_DEFAULTS["listen_model"]
    cpus: float = 4
    memory_gb: float = 3


class VoiceIn(BaseModel):
    voice: str = Field(min_length=1, max_length=120)
    model: str = Field(default="", max_length=200)   # of a speech server's; "": the voice's own


class ListenIn(BaseModel):
    server: str = Field(default="", max_length=60)   # "": the built-in one, with its own model
    model: str = Field(default="", max_length=200)


class ServerIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    url: str = Field(min_length=1, max_length=300)
    api_key: str | None = Field(default=None, max_length=500)   # None: as it was; "": none
    enabled: bool = True
    listen_model: str | None = Field(default=None, max_length=200)   # None: as it was; "": none, or it says itself


class SayIn(BaseModel):
    text: str = Field(min_length=1, max_length=sp.MAX_SAY)
    voice: str | None = Field(default=None, max_length=120)
    model: str = Field(default="", max_length=200)


def _ready() -> None:
    cfg = sp.get_config()
    if not cfg["enabled"]:
        raise HTTPException(409, "voice isn't set up yet: turn it on under Settings → Voice")
    if sp.get_state()["status"] not in ("ready", "unhealthy"):
        raise HTTPException(409, "the built-in speech server isn't ready yet (Settings → Voice shows what it's doing)")


@router.get("")
def get_speech() -> dict[str, Any]:
    return _view()


def _view() -> dict[str, Any]:
    srv, model = servers.listening()
    live_srv, live_model = live.chosen()
    return {**sp.view(rs.docker().enabled), "can_speak": servers.can_speak(), "servers": servers.view(),
            "can_listen": servers.can_listen(), "listening": {"server": srv.id if srv else "", "model": model},
            "live": {"server": live_srv.id if live_srv else "", "model": live_model}}


@router.post("", status_code=202)
async def deploy(body: DeployIn) -> dict[str, Any]:
    """Deploy it, or apply new settings (downloaded models are kept)."""
    if not rs.docker().enabled:
        raise HTTPException(409, "Agent HQ has no Docker access, so it can't run the built-in speech server: start the "
                                 "docker-proxy service and set AHQ_DOCKER_URL (docs/desktops-and-workbenches.md)")
    problem = sp.check_config(body.listen_model, body.cpus, body.memory_gb)
    if problem:
        raise HTTPException(422, problem)
    await sp.deploy(body.listen_model, body.cpus, body.memory_gb)
    return _view()


@router.put("/voice")
def default_voice(body: VoiceIn) -> dict[str, Any]:
    """The voice of agents that have none of their own."""
    voice, model = servers.choose(body.voice, body.model)
    if voice != body.voice:
        raise HTTPException(422, "there's no such voice")
    if model != body.model:
        raise HTTPException(422, "that model can't speak this voice")
    sp.save_config(voice=voice, voice_model=model)
    return _view()


@router.put("/listen")
def listen_with(body: ListenIn) -> dict[str, Any]:
    """Who turns what you say into text."""
    if body.server and body.model not in servers.listeners(_server(body.server)):
        raise HTTPException(422, "that server has no such model to listen with")
    sp.save_config(listen_on=body.server, listen_with=body.model if body.server else "")
    return _view()


@router.put("/live")
def listen_live_with(body: ListenIn) -> dict[str, Any]:
    """Who gives the text while you're still talking. server "": nobody."""
    if body.server and body.model not in live.models(_server(body.server)):
        raise HTTPException(422, "that server has no such model to listen live with")
    sp.save_config(live_on=body.server, live_with=body.model if body.server else "")
    return _view()


@sockets.websocket("/ws/speech/listen")
async def listen_live(ws: WebSocket, rate: int = servers.RATE) -> None:
    """What you say as text while you talk. In: sound as binary messages (16-bit little-endian mono,
    `rate` samples per second), then {"type": "stop"}. Out: {"type": "text", "text"} with what's new,
    and at the end {"type": "done", "text", "by"} with all of it, or {"type": "error", "detail"}."""
    await ws.accept()
    await live.relay(ws, rate)


@router.post("/check")
async def check_now() -> dict[str, Any]:
    """Speak and transcribe a sentence now (and fix what can be fixed)."""
    if not sp.get_config()["enabled"]:
        raise HTTPException(409, "the built-in speech server isn't deployed")
    await sp.ensure(full=True)
    return _view()


@router.post("/restart")
async def restart() -> dict[str, Any]:
    if not sp.get_config()["enabled"]:
        raise HTTPException(409, "the built-in speech server isn't deployed")
    try:
        await sp.restart()
    except rs.DockerError as e:
        raise HTTPException(502, str(e)) from e
    sp.wake()
    return _view()


@router.delete("")
async def remove(remove_models: bool = False) -> dict[str, Any]:
    try:
        await sp.remove(remove_models=remove_models)
    except rs.DockerError as e:
        raise HTTPException(502, str(e)) from e
    return _view()


@router.post("/transcribe")
async def transcribe(file: UploadFile = File(...)) -> dict[str, Any]:
    """A recording as text. The recording isn't kept. `stand_in`: why the built-in server listened in
    place of the one you chose. `by` and `ms`: what wrote it down, and how long that took."""
    if not servers.can_listen():
        _ready()
    data = await file.read(sp.MAX_AUDIO + 1)
    if len(data) > sp.MAX_AUDIO:
        raise HTTPException(413, f"the recording is larger than {sp.MAX_AUDIO // 1024 // 1024} MB")
    if not data:
        raise HTTPException(422, "the recording is empty")
    began = time.monotonic()
    srv, model = servers.listening()
    try:
        text, why = await servers.hear(data, file.filename or "speech.webm",
                                   file.content_type or "application/octet-stream", sp.names_hint())
    except sp.SpeechError as e:
        raise HTTPException(502, str(e)) from None
    by = f"{model} on {srv.name}" if srv is not None and not why else f"{sp.get_config()['listen_model']} (built in)"
    return {"text": text, "by": by, "ms": int((time.monotonic() - began) * 1000), **({"stand_in": why} if why else {})}


@router.post("/say")
async def say(body: SayIn) -> StreamingResponse:
    """Text as sound while it's being made: raw PCM, 24 kHz, 16-bit little-endian, mono. X-Voice
    says which voice speaks. When a stock one stands in for a speech server's, X-Stand-In says why
    (percent-encoded), and X-By and X-First-Sound what spoke and after how many ms."""
    if not servers.can_speak():
        _ready()
    began = time.monotonic()
    try:
        audio, voice, problem = await servers.stream(body.text, body.voice, body.model)
    except sp.SpeechError as e:
        raise HTTPException(502, str(e)) from None
    return StreamingResponse(audio, media_type="audio/pcm", headers={
        "Cache-Control": "no-store", "X-Accel-Buffering": "no", "X-Sample-Rate": str(servers.RATE), "X-Voice": voice,
        "X-By": quote(servers.spoken_by(voice, "" if problem else body.model or "")),
        "X-First-Sound": str(int((time.monotonic() - began) * 1000)),
        **({"X-Stand-In": quote(problem)} if problem else {})})


class HeardIn(BaseModel):
    by: str = Field(default="", max_length=200)
    ms: int = Field(default=0, ge=0, le=600_000)
    seconds: float = Field(default=0, ge=0, le=600)   # of sound


class SpokeIn(BaseModel):
    by: str = Field(default="", max_length=200)
    voice: str = Field(default="", max_length=200)
    ms: int = Field(default=0, ge=0, le=600_000)
    chars: int = Field(default=0, ge=0, le=100_000)


class TimesIn(BaseModel):
    """One spoken answer, in seconds (app/voice_times.py)."""
    job_id: str = Field(min_length=1, max_length=64)
    listen: float = Field(ge=0, le=600)
    think: float = Field(ge=0, le=3600)
    speak: float = Field(ge=0, le=600)
    ago: float = Field(default=0, ge=-10, le=60)   # since the first sound; below 0 when it is about to start
    heard: HeardIn = HeardIn()
    spoke: SpokeIn = SpokeIn()


@router.post("/times", status_code=204)
async def times(body: TimesIn, request: Request) -> None:
    """How long the parts of a spoken answer took, as the page heard it: for Phoenix and the log."""
    with session() as s:
        job = s.get(Job, body.job_id)
        agent = s.get(AgentDef, job.assignee_agent_id) if job else None
    if job is None or agent is None or not (job.meta or {}).get("voice"):
        raise HTTPException(404, "no such spoken answer")
    await voice_times.report(request.app.state.broker.r, job, agent.name, **body.model_dump(exclude={"job_id"}))


@router.get("/messages/{message_id}")
def message_parts(message_id: str, brief: bool = False) -> dict[str, Any]:
    """An agent's reply as pieces to speak in turn, and the voice (and its model) to say them in."""
    with session() as s:
        m = s.get(Message, message_id)
        if m is None or m.role != Role.agent:
            raise HTTPException(404, "no such reply")
        agent = s.get(AgentDef, m.agent_id) if m.agent_id else None
        wanted = (agent.voice, agent.voice_model) if agent else ("", "")
        text = m.content
        if brief and (m.meta or {}).get("kind") == "huddle_finding":  # what it found, not the details
            text = text.split("\n\n", 1)[0]
    voice, model = servers.choose(*wanted)
    return {"voice": voice, "model": model, "parts": sp.parts(text, brief)}


# --------------------------------------------------------------------------- speech servers


def _server(server_id: str) -> SpeechServer:
    with session() as s:
        srv = s.get(SpeechServer, server_id)
    if srv is None:
        raise HTTPException(404, "no such speech server")
    return srv


async def _save_server(srv: SpeechServer, body: ServerIn) -> dict[str, Any]:
    try:
        srv.url = servers.check_url(body.url)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    srv.name, srv.enabled = " ".join(body.name.split()), body.enabled
    if body.api_key is not None:
        srv.api_key = body.api_key.strip() or None
    if body.listen_model is not None:
        srv.listen_model = body.listen_model.strip()
    with session() as s:
        other = s.exec(select(SpeechServer).where(SpeechServer.name == srv.name)).first()
        if other and other.id != srv.id:
            raise HTTPException(409, f"there's already a speech server called {srv.name}")
    if srv.enabled:  # it has to work to be saved, so a typo shows at once
        try:
            seen = await servers.try_out(srv)
        except sp.SpeechError as e:
            raise HTTPException(502, str(e)) from None
        servers.take_note(srv, seen)
        srv.error, srv.checked_at = "", sp.now()
    with session() as s:
        s.merge(srv)
        s.commit()
    return _view()


@router.post("/servers", status_code=201)
async def add_server(body: ServerIn) -> dict[str, Any]:
    return await _save_server(SpeechServer(name=body.name, url=body.url), body)


@router.put("/servers/{server_id}")
async def change_server(server_id: str, body: ServerIn) -> dict[str, Any]:
    return await _save_server(_server(server_id), body)


@router.post("/servers/{server_id}/check")
async def check_server(server_id: str) -> dict[str, Any]:
    _server(server_id)
    await servers.refresh(server_id)
    return _view()


@router.delete("/servers/{server_id}")
def remove_server(server_id: str) -> dict[str, Any]:
    """Forget a server, with Agent HQ's records of its voices. The voices stay on the server."""
    _server(server_id)
    with session() as s:
        for v in s.exec(select(SpeechVoice).where(SpeechVoice.server_id == server_id)).all():
            s.delete(v)
        s.flush()
        s.delete(s.get(SpeechServer, server_id))
        s.commit()
    if sp.get_config()["listen_on"] == server_id:
        sp.save_config(listen_on="", listen_with="")
    if sp.get_config()["live_on"] == server_id:
        sp.save_config(live_on="", live_with="")
    return _view()


async def _recording(file: UploadFile) -> bytes:
    data = await file.read(servers.MAX_RECORDING + 1)
    if len(data) > servers.MAX_RECORDING:
        raise HTTPException(413, f"the recording is larger than {servers.MAX_RECORDING // 1024 // 1024} MB")
    if not data:
        raise HTTPException(422, "the recording is empty")
    return data


@router.post("/recording")
async def check_recording(file: UploadFile = File(...), server: str | None = None, model: str = "") -> dict[str, Any]:
    """How good a recording is for a voice (on this server, for this model of it or for all), and
    what's said in it. It isn't kept."""
    srv = _server(server) if server else None
    data = await _recording(file)
    try:
        return await servers.check_recording(data, srv, model)
    except (sp.SpeechError, ValueError) as e:
        raise HTTPException(422, str(e)) from None


@router.post("/servers/{server_id}/voices", status_code=201)
async def add_voice(request: Request, server_id: str, file: UploadFile = File(...), name: str = Form(..., max_length=100),
                    person: str = Form(..., max_length=120), transcript: str = Form("", max_length=2000),
                    permission: bool = Form(False), model: str = Form("", max_length=200)) -> dict[str, Any]:
    """Make a voice from a recording of someone who agreed to it. model: for only this one of the
    server's; "": for all of them, so with what the most demanding one needs."""
    if not permission:
        raise HTTPException(422, "confirm that the person agreed to have their voice used")
    if not person.strip():
        raise HTTPException(422, "say whose voice it is")
    try:
        needs_text = servers.choice(_server(server_id), model)["needs_text"]
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    if needs_text and not transcript.strip():
        raise HTTPException(422, "write down what's said in the recording: the voice needs it to sound right")
    try:
        name = servers.check_name(name)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    user = getattr(request.state, "user", None)
    try:
        await servers.add_voice(server_id, name, person, transcript, await _recording(file), user.username if user else "", model)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except FileExistsError as e:
        raise HTTPException(409, str(e)) from None
    except sp.SpeechError as e:
        raise HTTPException(422, str(e)) from None
    return _view()


@router.delete("/servers/{server_id}/voices/{name}")
async def delete_server_voice(server_id: str, name: str) -> dict[str, Any]:
    """Delete one of a server's voices there, also one that wasn't made in Agent HQ. The name is the
    server's own. Its agents go back to the default voice."""
    try:
        await servers.delete_server_voice(server_id, name)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except sp.SpeechError as e:
        raise HTTPException(502, str(e)) from None
    return _view()


@router.delete("/voices/{voice_id}")
async def delete_voice(voice_id: str) -> dict[str, Any]:
    """Delete a voice you added, its recording included. Its agents go back to the default voice."""
    try:
        await servers.delete_voice(voice_id)
    except LookupError as e:
        raise HTTPException(404, str(e)) from None
    except sp.SpeechError as e:
        raise HTTPException(502, str(e)) from None
    return _view()
