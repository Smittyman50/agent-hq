"""Settings -> Voice, and the chat's microphone and speaker buttons (app/speech.py)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, File, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field

from .. import resources as rs
from .. import speech as sp
from ..db import session
from ..models import AgentDef, Message, Role

router = APIRouter(prefix="/api/speech", tags=["speech"])


class DeployIn(BaseModel):
    listen_model: str = sp.CONFIG_DEFAULTS["listen_model"]
    cpus: float = 4
    memory_gb: float = 3


class VoiceIn(BaseModel):
    voice: str = Field(min_length=1, max_length=80)


class SayIn(BaseModel):
    text: str = Field(min_length=1, max_length=sp.MAX_SAY)
    voice: str | None = Field(default=None, max_length=80)


def _ready() -> None:
    cfg = sp.get_config()
    if not cfg["enabled"]:
        raise HTTPException(409, "voice isn't set up yet: turn it on under Settings → Voice")
    if sp.get_state()["status"] not in ("ready", "unhealthy"):
        raise HTTPException(409, "the speech service isn't ready yet (Settings → Voice shows what it's doing)")


@router.get("")
def get_speech() -> dict[str, Any]:
    return sp.view(rs.docker().enabled)


@router.post("", status_code=202)
async def deploy(body: DeployIn) -> dict[str, Any]:
    """Deploy it, or apply new settings (downloaded models are kept)."""
    if not rs.docker().enabled:
        raise HTTPException(409, "Agent HQ has no Docker access, so it can't run the speech service: start the "
                                 "docker-proxy service and set AHQ_DOCKER_URL (docs/desktops-and-workbenches.md)")
    problem = sp.check_config(body.listen_model, body.cpus, body.memory_gb)
    if problem:
        raise HTTPException(422, problem)
    await sp.deploy(body.listen_model, body.cpus, body.memory_gb)
    return sp.view(True)


@router.put("/voice")
def default_voice(body: VoiceIn) -> dict[str, Any]:
    """The voice of agents that have none of their own."""
    have = [v["id"] for v in sp.get_state()["voices"]]
    if have and body.voice not in have:
        raise HTTPException(422, "there's no such voice")
    sp.save_config(voice=body.voice)
    return sp.view(rs.docker().enabled)


@router.post("/check")
async def check_now() -> dict[str, Any]:
    """Speak and transcribe a sentence now (and fix what can be fixed)."""
    if not sp.get_config()["enabled"]:
        raise HTTPException(409, "the speech service isn't deployed")
    await sp.ensure(full=True)
    return sp.view(rs.docker().enabled)


@router.post("/restart")
async def restart() -> dict[str, Any]:
    if not sp.get_config()["enabled"]:
        raise HTTPException(409, "the speech service isn't deployed")
    try:
        await sp.restart()
    except rs.DockerError as e:
        raise HTTPException(502, str(e)) from e
    sp.wake()
    return sp.view(True)


@router.delete("")
async def remove(remove_models: bool = False) -> dict[str, Any]:
    try:
        await sp.remove(remove_models=remove_models)
    except rs.DockerError as e:
        raise HTTPException(502, str(e)) from e
    return sp.view(rs.docker().enabled)


@router.post("/transcribe")
async def transcribe(file: UploadFile = File(...)) -> dict[str, str]:
    """A recording as text. The recording isn't kept."""
    _ready()
    data = await file.read(sp.MAX_AUDIO + 1)
    if len(data) > sp.MAX_AUDIO:
        raise HTTPException(413, f"the recording is larger than {sp.MAX_AUDIO // 1024 // 1024} MB")
    if not data:
        raise HTTPException(422, "the recording is empty")
    try:
        text = await sp.transcribe(data, file.filename or "speech.webm",
                                   file.content_type or "application/octet-stream", sp.names_hint())
    except sp.SpeechError as e:
        raise HTTPException(502, str(e)) from None
    return {"text": text}


@router.post("/say")
async def say(body: SayIn) -> Response:
    """Text as an MP3."""
    _ready()
    try:
        audio = await sp.say(body.text, body.voice)
    except sp.SpeechError as e:
        raise HTTPException(502, str(e)) from None
    return Response(audio, media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@router.get("/messages/{message_id}")
def message_parts(message_id: str, brief: bool = False) -> dict[str, Any]:
    """An agent's reply as pieces to speak in turn, and the voice to say them in."""
    with session() as s:
        m = s.get(Message, message_id)
        if m is None or m.role != Role.agent:
            raise HTTPException(404, "no such reply")
        agent = s.get(AgentDef, m.agent_id) if m.agent_id else None
        voice = agent.voice if agent else ""
        text = m.content
    return {"voice": sp.pick_voice(voice), "parts": sp.parts(text, brief)}
