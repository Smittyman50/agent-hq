"""Speech servers of your own: their voices, sound passed on as it's made, a stock voice standing in,
and voices made from recordings.

The server is a fake of qwentts.cpp's tts-server over real HTTP, answering as the real one was seen
to: voices in memory unless it saves them, raw PCM in pieces, WAV recordings only, 400 for an
unknown voice. With `models` it's a server with several, which says which of them speak each voice."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import subprocess
import sys
import wave

import pytest
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse

from app import db, speech_servers
from app.models import SpeechServer, SpeechVoice

from .test_embedder import FakeTEI
from .test_speech import docker, ready, reply, server  # noqa: F401  (fixtures)

PIECE = b"\x01\x02" * 1000


class FakeTTS(FakeTEI):
    """mode: ok | broken (speaking answers 500) | silent (200 with nothing) | cut (stops part way) | key"""

    def __init__(self) -> None:
        self.mode, self.saves = "ok", False
        self.voices: dict[str, dict] = {"duke": {}}
        self.models: dict[str, dict] = {}   # several: {id: {loaded, seconds, needs_text}}, the first is the default
        self.trouble: dict[str, tuple[int, dict]] = {}   # model -> the status and headers it answers with
        self.said: list[dict] = []
        self.pieces_sent = 0
        self.gap = 0.0
        self.port, self.server = 0, None
        self.app = FastAPI()
        self.app.get("/v1/audio/voices")(self._list)
        self.app.get("/v1/models")(self._model_list)
        self.app.post("/v1/audio/voices")(self._add)
        self.app.delete("/v1/audio/voices/{name}")(self._delete)
        self.app.post("/v1/audio/speech")(self._speak)
        self.app.post("/v1/audio/transcriptions")(self._transcribe)
        self.ears: list[str] = []                 # models that turn speech into text
        self.says_so, self.only_wav, self.mute = True, False, False
        self.heard: list[dict] = []
        # Listening live (test_live_listening.py), as Syrinx does it. live_mode: ok | busy | dies (after two
        # pieces of text) | stuck (never finishes) | 401 | 403 | 404
        self.live: list[str] = []
        self.live_mode, self.live_text = "ok", ["It's a ma", "tter of", " time."]
        self.live_sound, self.live_asked, self.live_open, self.live_seen = b"", {}, 0, 0
        self.app.websocket("/v1/realtime")(self._realtime)

    async def _realtime(self, ws: WebSocket):
        self.live_seen += 1
        self.live_asked = {"headers": dict(ws.headers), "query": dict(ws.query_params)}
        self.live_sound = b""
        if self.live_mode.isdecimal():
            return await ws.send_denial_response(JSONResponse({}, status_code=int(self.live_mode)))
        await ws.accept()
        self.live_open += 1
        kind = "conversation.item.input_audio_transcription."
        left = list(self.live_text)
        try:
            await ws.send_json({"type": "session.created"})
            while True:
                m = json.loads(await ws.receive_text())
                if m["type"] == "session.update":
                    self.live_asked["session"] = m["session"]
                    if self.live_mode == "busy":
                        await ws.send_json({"type": "error", "error": {"message": "the model is busy"}})
                        return await ws.close(1013)
                elif m["type"] == "input_audio_buffer.append":
                    self.live_sound += base64.b64decode(m["audio"])
                    if left:
                        await ws.send_json({"type": kind + "delta", "delta": left.pop(0)})
                    if self.live_mode == "dies" and len(self.live_text) - len(left) == 2:
                        return await ws.close(1011)
                elif m["type"] == "input_audio_buffer.commit" and self.live_mode != "stuck":
                    await ws.send_json({"type": "input_audio_buffer.committed"})
                    for d in left:
                        await ws.send_json({"type": kind + "delta", "delta": d})
                    await ws.send_json({"type": kind + "completed", "transcript": "".join(self.live_text)})
        except WebSocketDisconnect:
            pass
        finally:
            self.live_open -= 1

    def restart(self) -> None:
        if not self.saves:
            self.voices = {}

    async def _list(self, request: Request):
        if self.mode == "key" and request.headers.get("authorization") != "Bearer sesame":
            return JSONResponse({}, status_code=401)
        if self.mute:  # it only listens
            return JSONResponse({"detail": "Not Found"}, status_code=404)
        return {"voices": [{"name": n, "kind": "registered", **self._speakers(n)} for n in self.voices], "saved": self.saves}

    def _speakers(self, name: str) -> dict:
        v = self.voices[name]
        ids = [m for m, x in self.models.items() if (v.get("text", "x") or not x.get("needs_text"))
               and v.get("seconds", 0) <= x.get("seconds", 30) + 0.5]
        return {"models": ids, "default_model": v.get("model") or ids[0]} if self.models else {}

    async def _transcribe(self, request: Request):
        form = await request.form()
        data = await form["file"].read()
        self.heard.append({**{k: v for k, v in form.items() if k != "file"}, "wav": data[:4] == b"RIFF"})
        if self.mode == "broken":
            return JSONResponse({"error": {"message": "out of order"}}, status_code=500)
        if form["model"] not in self.ears:
            return JSONResponse({"error": {"message": f"no model {form['model']}"}}, status_code=404)
        if self.only_wav and data[:4] != b"RIFF":
            return JSONResponse({"error": {"message": "failed to read audio"}}, status_code=400)
        return {"text": " Heard elsewhere. "}

    async def _model_list(self):
        if self.live:
            rows = [{"id": m, "can_transcribe": False, "can_transcribe_live": True, "can_clone": False, "loaded": False} for m in self.live]
            return {"data": rows + [{"id": m, "can_transcribe": True, "can_transcribe_live": False} for m in self.ears]
                    + ([] if self.mute else [{"id": "qwen3-tts", "can_transcribe": False, "can_clone": True}])}
        if self.ears:
            ears = [{"id": m, **({"can_transcribe": True} if self.says_so else {})} for m in self.ears]
            return {"data": ears + ([] if self.mute else [{"id": "qwen3-tts"}])}
        if self.models:
            return {"data": [{"id": m, "default": i == 0, "loaded": x["loaded"], "can_clone": True,
                              **({"max_reference_seconds": x["seconds"], "needs_transcript": x["needs_text"]} if "seconds" in x else {})}
                             for i, (m, x) in enumerate(self.models.items())]}
        return {"data": [{"id": "qwen3-tts"}]}

    async def _add(self, request: Request):
        b = await request.json()
        wav = base64.b64decode(b["wav_b64"])
        if wav[:4] != b"RIFF":
            return JSONResponse({"error": {"message": "cannot decode the WAV payload"}}, status_code=400)
        self.voices[b["name"]] = {"text": b.get("ref_text", ""), "wav": wav}
        if self.models:
            with wave.open(io.BytesIO(wav)) as w:
                self.voices[b["name"]] |= {"seconds": w.getnframes() / w.getframerate(), "model": b.get("default_model")}
            if b.get("default_model") not in (None, *self._speakers(b["name"])["models"]):
                del self.voices[b["name"]]
                return JSONResponse({"error": {"message": f"{b['default_model']} can't use it"}}, status_code=400)
        return {"status": "registered"}

    async def _delete(self, name: str):
        if self.mode == "broken":
            return JSONResponse({"error": {"message": "disk error"}}, status_code=500)
        return {} if self.voices.pop(name, None) is not None else JSONResponse({}, status_code=404)

    async def _speak(self, request: Request):
        b = await request.json()
        self.said.append(b)
        if self.mode == "broken":
            return JSONResponse({"error": {"message": "out of order"}}, status_code=500)
        if b["voice"] not in self.voices:
            return JSONResponse({"error": {"message": f"unknown voice '{b['voice']}'"}}, status_code=404 if self.models else 400)
        if self.models:
            can = self._speakers(b["voice"])
            model = b.get("model") or can["default_model"]
            if model not in can["models"]:
                return JSONResponse({"error": {"message": f"{model} can't speak it"}}, status_code=400)
            if model in self.trouble:
                status, headers = self.trouble[model]
                return JSONResponse({"error": {"message": f"{model} is still loading"}}, status_code=status, headers=headers)

        async def sound():
            for i in range(0 if self.mode == "silent" else 5):
                if self.mode == "cut" and i == 2:
                    raise RuntimeError("cut")
                self.pieces_sent += 1
                yield PIECE[:1999] if i == 0 else PIECE[1999:] + PIECE if i == 1 else PIECE
                await asyncio.sleep(self.gap)
        return StreamingResponse(sound(), media_type="audio/pcm")


@pytest.fixture
def tts():
    fake = FakeTTS()
    fake.start()
    yield fake
    fake.stop()


def tone(seconds: float, loud: float = 9000, noise: int = 0, rate: int = 44_100, channels: int = 2, pad: float = 1.0) -> bytes:
    """Something shaped like talking (loud and quiet by turns), with silence at both ends."""
    n, out = 0, bytearray()
    import random

    rnd = random.Random(1)
    for i in range(int((seconds + 2 * pad) * rate)):
        t = i / rate - pad
        x = loud * math.sin(2 * math.pi * 170 * t) * (0.5 + 0.5 * math.sin(2 * math.pi * 1.5 * t)) if 0 <= t < seconds else 0
        x = max(-32768, min(32767, int(x + (rnd.randint(-noise, noise) if noise else 0))))
        out += x.to_bytes(2, "little", signed=True) * channels
        n += 1
    b = io.BytesIO()
    with wave.open(b, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(out))
    return b.getvalue()


@pytest.fixture(scope="module")
def recording() -> bytes:
    return tone(9)


async def add_server(hq, tts, **body) -> dict:
    r = await hq.http.post("/api/speech/servers", json={"name": "Lab voices", "url": tts.url + "/v1/", **body})
    assert r.status_code == 201, r.text
    return r.json()["servers"][0]


async def add_voice(hq, sid: str, data: bytes, **form):
    form = {"name": "Mary Ann", "person": "Mary Ann Example", "transcript": " Hello  there. ", "permission": "true", **form}
    return await hq.http.post(f"/api/speech/servers/{sid}/voices", data=form, files={"file": ("r.wav", data, "audio/wav")})


def kept() -> list[SpeechVoice]:
    from sqlmodel import select

    with db.session() as s:
        return list(s.exec(select(SpeechVoice)).all())


# --------------------------------------------------------------------------- servers


async def test_add_change_and_remove_a_server(hq, tts):
    srv = await add_server(hq, tts, api_key="secret")
    assert srv["url"] == tts.url and srv["model"] == "qwen3-tts" and srv["has_key"] and "secret" not in str(srv)
    assert [v["id"] for v in srv["voices"]] == [f"{srv['id']}:duke"] and srv["voices"][0]["library"] is None
    assert tts.said[-1]["voice"] == "duke"  # it was heard speaking before it was saved
    r = await hq.http.post("/api/speech/servers", json={"name": "Lab voices", "url": tts.url})
    assert r.status_code == 409
    r = await hq.http.put(f"/api/speech/servers/{srv['id']}", json={"name": "Renamed", "url": tts.url, "api_key": None})
    assert r.json()["servers"][0]["name"] == "Renamed" and r.json()["servers"][0]["has_key"]  # None keeps the key
    r = await hq.http.put(f"/api/speech/servers/{srv['id']}", json={"name": "Renamed", "url": tts.url, "api_key": ""})
    assert not r.json()["servers"][0]["has_key"]
    assert (await hq.http.delete(f"/api/speech/servers/{srv['id']}")).json()["servers"] == []


async def test_a_server_that_doesnt_work_isnt_saved(hq, tts):
    for url, status, word in (("ftp://x", 422, "http"), ("http://127.0.0.1:9", 502, "can't reach")):
        r = await hq.http.post("/api/speech/servers", json={"name": "A", "url": url})
        assert r.status_code == status and word in r.json()["detail"], r.text
    for mode, word in (("key", "API key"), ("broken", "couldn't speak"), ("silent", "without any sound")):
        tts.mode = mode
        r = await hq.http.post("/api/speech/servers", json={"name": "A", "url": tts.url})
        assert r.status_code == 502 and word in r.json()["detail"], r.text
    tts.mode = "key"
    assert (await add_server(hq, tts, api_key="sesame"))["error"] == ""


async def test_its_voices_speak_without_the_speech_service(hq, tts):
    assert (await hq.http.get("/api/speech")).json()["can_speak"] is False
    srv = await add_server(hq, tts)
    voice = f"{srv['id']}:duke"
    assert (await hq.http.get("/api/speech")).json()["can_speak"] is True
    a = await hq.agent(name="Duke", model="fake:x", voice=voice)
    got = (await hq.http.get(f"/api/speech/messages/{await reply(hq, a, 'All is well.')}")).json()
    assert got == {"voice": voice, "model": "", "parts": ["All is well."]}
    r = await hq.http.post("/api/speech/say", json={"text": "All is well.", "voice": voice})
    assert r.status_code == 200 and r.headers["x-voice"] == voice and r.content == PIECE * 5
    assert tts.said[-1] == {"model": "qwen3-tts", "voice": "duke", "input": "All is well.", "response_format": "pcm"}
    # An agent without a voice never borrows this one: a person's voice is for whom it was chosen.
    r = await hq.http.post("/api/speech/say", json={"text": "Hi."})
    assert r.status_code == 502 and "Settings → Voice" in r.json()["detail"]
    assert (await hq.http.put("/api/speech/voice", json={"voice": voice})).status_code == 200  # unless it's the default
    assert (await hq.http.post("/api/speech/say", json={"text": "Hi."})).headers["x-voice"] == voice


async def test_sound_is_passed_on_while_its_made_and_stops_when_you_do(hq, tts):
    srv = await add_server(hq, tts)
    tts.gap, tts.pieces_sent = 0.3, 0
    audio, *_ = await speech_servers.stream("A long one.", f"{srv['id']}:duke")
    first = await anext(audio)
    assert first == PIECE[:1998] and tts.pieces_sent <= 2  # whole samples, and the rest isn't made yet
    await audio.aclose()
    await asyncio.sleep(1)
    assert tts.pieces_sent < 5  # the server was let go


async def test_a_stock_voice_stands_in(hq, docker, server, tts):  # noqa: F811
    await ready(hq)
    srv = await add_server(hq, tts)
    voice = f"{srv['id']}:duke"

    async def say():
        return await hq.http.post("/api/speech/say", json={"text": "Hello there.", "voice": voice})

    assert (await say()).headers["x-voice"] == voice
    for mode in ("broken", "silent"):
        tts.mode = mode
        r = await say()
        assert r.status_code == 200 and r.headers["x-voice"] == "af_heart" and b"Hello there." in r.content
        asked = len(tts.said)
        assert (await say()).headers["x-voice"] == "af_heart" and len(tts.said) == asked  # not asked again for a while
        tts.mode = "ok"
        await speech_servers.refresh(srv["id"])  # a look finds it working: it's back
        assert (await say()).headers["x-voice"] == voice
    tts.mode = "cut"  # after sound has started there's no going back: it ends
    with pytest.raises(Exception):
        await say()
    tts.stop()
    await asyncio.sleep(0.3)
    assert (await say()).headers["x-voice"] == "af_heart"
    await speech_servers.refresh(srv["id"])
    view = (await hq.http.get("/api/speech")).json()["servers"][0]
    assert "can't reach" in view["error"] and [v["name"] for v in view["voices"]] == ["duke"]  # still listed


async def test_turned_off_or_removed_its_voices_fall_back(hq, docker, server, tts):  # noqa: F811
    await ready(hq)
    srv = await add_server(hq, tts)
    assert speech_servers.pick(f"{srv['id']}:duke") == f"{srv['id']}:duke"
    assert speech_servers.pick(f"{srv['id']}:nobody") == "af_heart"
    await hq.http.put(f"/api/speech/servers/{srv['id']}", json={"name": "L", "url": tts.url, "enabled": False})
    assert speech_servers.pick(f"{srv['id']}:duke") == "af_heart"
    await hq.http.delete(f"/api/speech/servers/{srv['id']}")
    assert speech_servers.pick(f"{srv['id']}:duke") == "af_heart"


# --------------------------------------------------------------------------- listening


async def send(hq, data: bytes = b"AUDIO:Heard here.", mime: str = "audio/webm") -> dict:
    r = await hq.http.post("/api/speech/transcribe", files={"file": ("s.webm", data, mime)})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d.pop("ms") >= 0 and d.pop("by").endswith(" (built in)") == bool("stand_in" in d or not speech_servers.listening()[0])
    return d


async def test_a_server_of_yours_listens(hq, docker, server, tts, recording):  # noqa: F811
    from .test_speech import SILENCE

    await ready(hq)
    await hq.agent(name="Hi-Tech", model="fake:x")
    tts.ears = ["whisper-large"]
    srv = await add_server(hq, tts)
    # It's one of its models, but not one that speaks, though it's the first in the list.
    assert srv["listens_with"] == ["whisper-large"] and srv["model"] == "qwen3-tts"
    assert srv["recording_for"][0]["models"] == ["qwen3-tts"]
    assert await send(hq) == {"text": "Heard here."} and tts.heard == []  # the built-in one, until you choose
    r = await hq.http.put("/api/speech/listen", json={"server": srv["id"], "model": "qwen3-tts"})
    assert r.status_code == 422
    r = await hq.http.put("/api/speech/listen", json={"server": srv["id"], "model": "whisper-large"})
    assert r.json()["listening"] == {"server": srv["id"], "model": "whisper-large"} and r.json()["can_listen"]
    assert await send(hq) == {"text": "Heard elsewhere."}
    assert tts.heard[-1] == {"model": "whisper-large", "response_format": "json", "prompt": "Hi-Tech.", "wav": False}
    asked = len(tts.heard)
    assert await send(hq, SILENCE) == {"text": ""} and len(tts.heard) == asked  # nobody spoke: it isn't asked
    r = await hq.http.post("/api/speech/recording", files={"file": ("r", recording, "audio/wav")})
    assert r.json()["transcript"] == "Heard elsewhere."

    tts.mode = "broken"
    got = await send(hq)
    assert got["text"] == "Heard here." and "out of order" in got["stand_in"]
    asked = len(tts.heard)
    assert (await send(hq))["text"] == "Heard here." and len(tts.heard) == asked  # left alone for a while
    tts.mode = "ok"
    speech_servers._away.clear()
    assert await send(hq) == {"text": "Heard elsewhere."}

    await hq.http.delete(f"/api/speech/servers/{srv['id']}")
    assert (await hq.http.get("/api/speech")).json()["listening"] == {"server": "", "model": ""}
    assert await send(hq) == {"text": "Heard here."}


async def test_one_that_only_listens_and_reads_only_wav(hq, tts, recording):
    tts.ears, tts.says_so, tts.only_wav, tts.mute = ["base.en"], False, True, True
    r = await hq.http.post("/api/speech/servers", json={"name": "Ears", "url": tts.url})
    assert r.status_code == 502 and "type in the model" in r.json()["detail"]
    r = await hq.http.post("/api/speech/servers", json={"name": "Ears", "url": tts.url, "listen_model": "tiny"})
    assert r.status_code == 502 and "no model tiny" in r.json()["detail"]  # tried before it's saved
    srv = await add_server(hq, tts, name="Ears", listen_model="base.en")
    assert srv["listens_with"] == ["base.en"] and srv["voices"] == [] and not srv["clones"]
    view = (await hq.http.get("/api/speech")).json()
    assert view["can_listen"] and not view["can_speak"]  # with no built-in server it listens without being chosen
    assert view["listening"] == {"server": srv["id"], "model": "base.en"}

    make = ("import av,io,sys\nsrc=av.open(io.BytesIO(sys.stdin.buffer.read())); b=io.BytesIO(); out=av.open(b,'w',format='webm'); "
            "st=out.add_stream('libopus',rate=48000); rs=av.AudioResampler(format='s16',layout='stereo',rate=48000)\n"
            "for f in src.decode(audio=0):\n  for g in rs.resample(f): g.pts=None; out.mux(st.encode(g))\n"
            "out.mux(st.encode(None)); out.close(); sys.stdout.buffer.write(b.getvalue())")
    webm = subprocess.run([sys.executable, "-c", make], input=recording, capture_output=True).stdout
    tts.heard.clear()
    assert await send(hq, webm) == {"text": "Heard elsewhere."}
    assert [h["wav"] for h in tts.heard] == [False, True]
    await send(hq, webm)
    assert [h["wav"] for h in tts.heard] == [False, True, True]  # it knows by now
    tts.mode = "broken"
    r = await hq.http.post("/api/speech/transcribe", files={"file": ("s.webm", webm, "audio/webm")})
    assert r.status_code == 502 and "out of order" in r.json()["detail"]  # nothing to stand in

    body = {"name": "Ears", "url": tts.url}
    tts.mode = "ok"
    r = await hq.http.put(f"/api/speech/servers/{srv['id']}", json=body)
    assert r.json()["servers"][0]["listen_model"] == "base.en"  # left out: as it was


# --------------------------------------------------------------------------- several models


@pytest.fixture
def many(tts):
    tts.saves = True
    tts.models = {"qwen": {"loaded": True, "seconds": 30.0, "needs_text": True},
                  "zonos": {"loaded": False, "seconds": 60.0, "needs_text": False}}
    tts.voices = {"anna": {"text": ""}, "duke": {"text": "Hello."}}   # nobody wrote down what anna says
    return tts


async def test_its_models_and_which_speak_each_voice(hq, many):
    srv = await add_server(hq, many)
    assert srv["model"] == "qwen" and srv["tells_models"] and srv["clones"]
    assert srv["models"] == [{"id": "qwen", "default": True, "loaded": True, "clones": True, "seconds": 30.0, "text": True, "listens": None},
                             {"id": "zonos", "default": False, "loaded": False, "clones": True, "seconds": 60.0, "text": False, "listens": None}]
    assert {v["name"]: (v["models"], v["default_model"]) for v in srv["voices"]} == {
        "anna": (["zonos"], "zonos"), "duke": (["qwen", "zonos"], "qwen")}
    assert many.said[-1]["voice"] == "duke"  # tried with a model that's loaded, though anna comes first
    many.models["zonos"]["loaded"] = True
    r = await hq.http.post(f"/api/speech/servers/{srv['id']}/check")
    assert r.json()["servers"][0]["models"][1]["loaded"] is True


async def test_a_server_with_one_model_says_no_more_than_before(hq, tts):
    srv = await add_server(hq, tts)
    assert srv["models"] == [{"id": "qwen3-tts", "default": True, "loaded": None, "clones": None, "seconds": None, "text": None, "listens": None}]
    assert not srv["tells_models"] and srv["recording_for"] == [{"model": "", "models": ["qwen3-tts"], "seconds": 30.0, "needs_text": True}]
    assert srv["voices"][0]["models"] == [] and srv["voices"][0]["default_model"] == ""


async def test_an_agent_speaks_with_the_model_chosen_for_it(hq, many):
    srv = await add_server(hq, many)
    duke, anna = f"{srv['id']}:duke", f"{srv['id']}:anna"

    async def speaks(**agent) -> tuple[dict, dict]:
        a = await hq.agent(model="fake:x", **agent)
        got = (await hq.http.get(f"/api/speech/messages/{await reply(hq, a, 'All is well.')}")).json()
        r = await hq.http.post("/api/speech/say", json={"text": "All is well.", "voice": got["voice"], "model": got["model"]})
        assert r.status_code == 200 and r.headers["x-voice"] == agent["voice"] and "x-stand-in" not in r.headers
        return got, many.said[-1]

    got, said = await speaks(name="A", voice=duke, voice_model="zonos")
    assert got["model"] == said["model"] == "zonos"
    got, said = await speaks(name="B", voice=duke)
    assert got["model"] == "" and "model" not in said  # no choice: the server's to make
    got, said = await speaks(name="C", voice=anna)
    assert "model" not in said
    got, said = await speaks(name="D", voice=anna, voice_model="qwen")  # it can't: the voice's own does
    assert got["model"] == "" and "model" not in said
    r = await hq.http.post("/api/agents", json={"name": "Odd", "model": "fake:x", "voice_model": "a;b"})
    assert r.status_code == 422


async def test_the_default_voice_has_a_model_too(hq, many):
    srv = await add_server(hq, many)
    anna = f"{srv['id']}:anna"
    r = await hq.http.put("/api/speech/voice", json={"voice": anna, "model": "qwen"})
    assert r.status_code == 422 and "can't speak" in r.json()["detail"]
    r = await hq.http.put("/api/speech/voice", json={"voice": anna, "model": "zonos"})
    assert (r.json()["voice"], r.json()["voice_model"]) == (anna, "zonos")
    await hq.http.post("/api/speech/say", json={"text": "Hi."})
    assert many.said[-1]["model"] == "zonos"
    r = await hq.http.put("/api/speech/voice", json={"voice": f"{srv['id']}:duke"})
    assert r.json()["voice_model"] == ""


async def test_one_models_trouble_leaves_the_others_alone(hq, docker, server, many, monkeypatch):  # noqa: F811
    from urllib.parse import unquote

    await ready(hq)
    srv = await add_server(hq, many)

    async def say(voice: str, model: str = ""):
        r = await hq.http.post("/api/speech/say", json={"text": "Hello there.", "voice": f"{srv['id']}:{voice}", "model": model})
        assert r.status_code == 200
        return r.headers["x-voice"].partition(":")[2] or r.headers["x-voice"], unquote(r.headers.get("x-stand-in", ""))

    many.trouble["zonos"] = (503, {"Retry-After": "5"})
    who, why = await say("duke", "zonos")
    assert who == "af_heart" and "zonos is still loading" in why
    asked = len(many.said)
    assert await say("anna") == ("af_heart", why) and len(many.said) == asked  # her own model is that one: not asked
    assert await say("duke") == ("duke", "")  # the other model speaks
    del many.trouble["zonos"]
    clock = speech_servers.time.monotonic
    monkeypatch.setattr(speech_servers.time, "monotonic", lambda: clock() + 6)  # it asked for 5 seconds
    assert await say("duke", "zonos") == ("duke", "")

    # What it refuses says nothing about the next request.
    many.trouble["zonos"] = (400, {})
    assert (await say("duke", "zonos"))[0] == "af_heart"
    del many.trouble["zonos"]
    assert await say("duke", "zonos") == ("duke", "")

    # A key it doesn't take is the whole server's trouble.
    many.trouble["zonos"] = (401, {})
    assert (await say("duke", "zonos"))[0] == "af_heart" and (await say("duke"))[0] == "af_heart"


async def test_a_voice_that_went_away_refreshes_the_list(hq, docker, server, many):  # noqa: F811
    await ready(hq)
    srv = await add_server(hq, many)
    del many.voices["anna"]
    r = await hq.http.post("/api/speech/say", json={"text": "Hi.", "voice": f"{srv['id']}:anna"})
    assert r.headers["x-voice"] == "af_heart"
    for _ in range(50):
        names = [v["name"] for v in (await hq.http.get("/api/speech")).json()["servers"][0]["voices"]]
        if names == ["duke"]:
            break
        await asyncio.sleep(0.1)
    assert names == ["duke"]


async def test_a_new_voice_is_for_all_models_or_for_one_that_takes_more(hq, many, recording):
    srv = await add_server(hq, many)
    assert srv["recording_for"] == [{"model": "", "models": ["qwen", "zonos"], "seconds": 30.0, "needs_text": True},
                                    {"model": "zonos", "models": ["zonos"], "seconds": 60.0, "needs_text": False}]

    async def add(data: bytes, **form):
        r = await add_voice(hq, srv["id"], data, **form)
        if r.status_code != 201:
            return r.status_code, r.json()["detail"]
        name = form.get("name", "Mary Ann")
        v = next(x for x in r.json()["servers"][0]["voices"] if x["name"] == name)
        return v["models"], v["default_model"]

    # For all of them: what the most demanding one needs.
    status, why = await add(recording, transcript=" ")
    assert status == 422 and "write down" in why
    assert await add(recording, name="Both") == (["qwen", "zonos"], "qwen")
    # For one: only what that one needs. Another that can use it all the same still speaks it.
    assert await add(recording, name="No text", transcript=" ", model="zonos") == (["zonos"], "zonos")
    assert await add(recording, name="Short", model="zonos") == (["qwen", "zonos"], "zonos")
    for model in ("qwen", "nope"):  # it takes no more than all of them do, so it's no choice of its own
        status, why = await add(recording, name="X", model=model)
        assert status == 422 and model in why

    long = tone(45, rate=8000, channels=1)
    status, why = await add(long, name="Long")
    assert status == 422 and "45 seconds long" in why and "30 is the most" in why
    assert await add(long, name="Long", model="zonos") == (["zonos"], "zonos")

    async def check(data: bytes, **params):
        return await hq.http.post("/api/speech/recording", params=params, files={"file": ("r", data, "audio/wav")})

    r = (await check(long, server=srv["id"])).json()
    assert r["problem"] == "It's 45 seconds long, and qwen can use 30 at most." and r["fits"] == ["zonos"]
    r = (await check(long, server=srv["id"], model="zonos")).json()
    assert (r["problem"], r["fits"], r["advice"]) == ("", [], [])
    r = (await check(recording, server=srv["id"], model="zonos")).json()
    assert any("30 to 60 seconds" in a for a in r["advice"])  # short, for what this one takes
    assert (await check(recording, server=srv["id"])).json()["advice"] == []
    r = await check(tone(63, rate=8000, channels=1), server=srv["id"])
    assert r.status_code == 422 and "60 is the most" in r.json()["detail"]
    assert (await check(long)).status_code == 422  # no server said it takes more
    assert (await check(recording, server="nope")).status_code == 404
    assert (await check(recording, server=srv["id"], model="nope")).status_code == 422


async def test_models_that_dont_say_what_they_take(hq, many, recording):
    for m in many.models.values():
        m.pop("seconds")
    srv = await add_server(hq, many)
    assert srv["recording_for"] == [{"model": "", "models": ["qwen", "zonos"], "seconds": 30.0, "needs_text": True}]


# --------------------------------------------------------------------------- voices from recordings


async def test_permission_and_details_are_required(hq, tts, recording):
    srv = await add_server(hq, tts)
    for form, word in (({"permission": "false"}, "agreed"), ({"person": " "}, "whose"), ({"transcript": " "}, "write down"),
                       ({"name": "../x"}, "name"), ({"name": "a/b"}, "name"), ({"name": "x" * 65}, "name")):
        r = await add_voice(hq, srv["id"], recording, **form)
        assert r.status_code == 422 and word in r.json()["detail"], r.text
    assert list(tts.voices) == ["duke"] and kept() == []
    assert (await add_voice(hq, srv["id"], recording, name="Duke")).status_code == 409
    assert (await add_voice(hq, "nope", recording)).status_code == 404


async def test_a_server_that_forgets_gets_its_voices_back(hq, tts, recording):
    srv = await add_server(hq, tts)
    r = await add_voice(hq, srv["id"], recording)
    assert r.status_code == 201, r.text
    v = next(x for x in r.json()["servers"][0]["voices"] if x["library"])
    assert v["name"] == "Mary Ann" and v["id"] == f"{srv['id']}:mary ann" and v["library"]["person"] == "Mary Ann Example" and v["library"]["confirmed_at"]
    assert v["library"]["copy_here"] and "recording" not in v["library"]
    sent = tts.voices["mary ann"]
    assert sent["text"] == "Hello there."
    with wave.open(io.BytesIO(sent["wav"])) as w:  # 24 kHz mono, with the silence cut off
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (24_000, 1, 2)
        assert 8.5 < w.getnframes() / 24_000 < 9.7
    tts.restart()
    assert tts.voices == {}
    await speech_servers.refresh(srv["id"])
    assert tts.voices == {"mary ann": sent}

    # Now it runs a version that saves them: the copy here is handed over, and dropped.
    tts.saves = True
    await speech_servers.refresh(srv["id"])
    assert [x.recording for x in kept()] == [None]
    tts.voices = {}  # deleted there: Agent HQ says so, and has nothing to add
    r = await hq.http.post(f"/api/speech/servers/{srv['id']}/check")
    assert [(x["name"], x["here"]) for x in r.json()["servers"][0]["voices"]] == [("Mary Ann", False)]
    assert (await add_voice(hq, srv["id"], recording)).status_code == 201 and len(kept()) == 1  # and can be made again


async def test_a_name_keeps_its_capitals(hq, tts, recording):
    srv = await add_server(hq, tts)
    r = await add_voice(hq, srv["id"], recording, name="  McKay   Jr ")
    v = next(x for x in r.json()["servers"][0]["voices"] if x["library"])
    assert v["name"] == "McKay Jr" and "mckay jr" in tts.voices  # the server is spoken to in lowercase
    r = await hq.http.post("/api/speech/say", json={"text": "Hi.", "voice": v["id"]})
    assert r.headers["x-voice"] == v["id"] and tts.said[-1]["voice"] == "mckay jr"
    r = await add_voice(hq, srv["id"], recording, name="MCKAY JR")  # the same voice to the server
    assert r.status_code == 409 and len(kept()) == 1


def test_a_name_from_before_capitals_were_kept():
    assert speech_servers._shown("mary", "", "Mary Example") == "Mary"
    assert speech_servers._shown("ann", "", "Annette Example") == "ann"  # part of another name isn't it
    assert speech_servers._shown("mary", "MARY", "Mary Example") == "MARY"


async def test_a_server_that_saves_keeps_the_only_copy(hq, tts, recording):
    tts.saves = True
    srv = await add_server(hq, tts)
    r = await add_voice(hq, srv["id"], recording)
    v = next(x for x in r.json()["servers"][0]["voices"] if x["library"])
    assert not v["library"]["copy_here"] and [x.recording for x in kept()] == [None]


async def test_deleting_a_voice_deletes_it_on_the_server_first(hq, tts, recording):
    srv = await add_server(hq, tts)
    r = await add_voice(hq, srv["id"], recording)
    v = next(x for x in r.json()["servers"][0]["voices"] if x["library"])
    a = await hq.agent(name="Ann", model="fake:x", voice=v["id"])
    view = (await hq.http.get("/api/speech")).json()["servers"][0]["voices"]
    assert next(x for x in view if x["library"])["agents"] == ["Ann"] and a["voice"] == f"{srv['id']}:mary ann"
    tts.mode = "broken"
    r = await hq.http.delete(f"/api/speech/voices/{v['library']['id']}")
    assert r.status_code == 502 and "disk error" in r.json()["detail"] and len(kept()) == 1  # not gone: says so
    tts.mode = "ok"
    # A look at the same moment must not put it back.
    r, _ = await asyncio.gather(hq.http.delete(f"/api/speech/voices/{v['library']['id']}"), speech_servers.refresh(srv["id"]))
    await speech_servers.refresh(srv["id"])
    assert r.status_code == 200 and list(tts.voices) == ["duke"] and kept() == []
    assert (await hq.http.delete(f"/api/speech/voices/{v['library']['id']}")).status_code == 404


async def test_a_voice_that_wasnt_made_here_can_be_deleted(hq, tts, recording):
    srv = await add_server(hq, tts)
    tts.voices["old one"] = {}
    await speech_servers.refresh(srv["id"])
    a = await hq.agent(name="Ann", model="fake:x", voice=f"{srv['id']}:old one")
    url = f"/api/speech/servers/{srv['id']}/voices/"
    tts.mode = "broken"
    r = await hq.http.delete(url + "old%20one")
    assert r.status_code == 502 and "disk error" in r.json()["detail"] and "old one" in tts.voices
    tts.mode = "ok"
    r = await hq.http.delete(url + "old%20one")
    assert r.status_code == 200 and [v["name"] for v in r.json()["servers"][0]["voices"]] == ["duke"] == list(tts.voices)
    assert speech_servers._usable(a["voice"]) is None  # its agent has the default voice now
    assert (await hq.http.delete(url + "old%20one")).status_code == 404
    assert (await hq.http.delete("/api/speech/servers/nope/voices/duke")).status_code == 404
    await add_voice(hq, srv["id"], recording)  # one that was: Agent HQ's record of it goes too
    assert (await hq.http.delete(url + "mary%20ann")).status_code == 200
    assert kept() == [] and list(tts.voices) == ["duke"]


async def test_removing_a_server_drops_its_recordings(hq, tts, recording):
    srv = await add_server(hq, tts)
    await add_voice(hq, srv["id"], recording)
    await hq.http.delete(f"/api/speech/servers/{srv['id']}")
    assert kept() == [] and "mary ann" in tts.voices


async def test_recordings_are_checked(hq, docker, server, recording):  # noqa: F811
    await ready(hq)

    async def check(data: bytes):
        return await hq.http.post("/api/speech/recording", files={"file": ("r", data, "audio/wav")})

    r = (await check(recording)).json()
    assert 8.5 < r["seconds"] < 9.7 and r["advice"] == [] and r["transcript"]
    for data, word in ((tone(1.5), "seconds of speech"), (tone(33), "seconds long"), (tone(5, loud=5), "silent"),
                       (b"not a sound" * 50, "can be read")):
        r = await check(data)
        assert r.status_code == 422 and word in r.json()["detail"], (word, r.text)
    for data, word in ((tone(5), "short"), (tone(9, loud=60_000), "too loud"), (tone(9, loud=500), "quiet"),
                       (tone(9, noise=2000), "noise")):
        r = await check(data)
        assert r.status_code == 200 and any(word in a for a in r.json()["advice"]), (word, r.text)


def test_other_formats_are_read(recording):
    make = ("import av,io,sys\n"
            "src=av.open(io.BytesIO(sys.stdin.buffer.read())); b=io.BytesIO(); out=av.open(b,'w',format=sys.argv[1]); "
            "st=out.add_stream(sys.argv[2],rate=48000); rs=av.AudioResampler(format=st.codec_context.format or 's16',layout='stereo',rate=48000,frame_size=0)\n"
            "for f in src.decode(audio=0):\n  for g in rs.resample(f): g.pts=None; out.mux(st.encode(g))\n"
            "out.mux(st.encode(None)); out.close(); sys.stdout.buffer.write(b.getvalue())")
    for fmt, codec in (("webm", "libopus"), ("mp4", "aac"), ("mp3", "libmp3lame")):
        made = subprocess.run([sys.executable, "-c", make, fmt, codec], input=recording, capture_output=True)
        assert made.returncode == 0, made.stderr.decode()[-800:]
        got, wav = speech_servers._prepare(made.stdout)
        assert 8.5 < got["seconds"] < 9.8 and wav[:4] == b"RIFF", fmt


def test_ffmpeg_stays_out_of_agent_hqs_process():
    r = subprocess.run([sys.executable, "-c", "import sys, app.speech_servers, app.api.speech; print('av' in sys.modules)"],
                       capture_output=True, text=True)
    assert r.stdout.strip() == "False", r.stderr


async def test_the_key_and_recordings_never_leave(hq, tts, recording):
    srv = await add_server(hq, tts, api_key="very-secret")
    await add_voice(hq, srv["id"], recording)
    text = (await hq.http.get("/api/speech")).text
    assert "very-secret" not in text and "UklGR" not in text and "RIFF" not in text
    with db.session() as s:
        assert s.get(SpeechServer, srv["id"]).api_key == "very-secret"
