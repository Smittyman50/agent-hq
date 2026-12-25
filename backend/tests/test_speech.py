"""Voice: the speech service Agent HQ deploys from Settings -> Voice, transcribing what you say,
and reading replies aloud.

Docker is the fake engine from test_embedder. The speech server is a fake one over real HTTP
that behaves as Speaches was seen to: models downloaded on request, an empty 200 for a voice it
doesn't know, and words made up for silence unless voice detection is asked first."""

from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app import db, resources, speech
from app.config import reload_settings
from app.models import Message, Role

from .test_embedder import EmbedDocker, FakeTEI

SILENCE = b"SILENCE"
VOICES = [{"id": "af_heart", "language": "en-us", "gender": "female"},
          {"id": "bm_george", "language": "en-gb", "gender": "male"}]


class FakeSpeaches(FakeTEI):
    """mode: ok | loading | deaf (transcribes nonsense) | broken (speaking answers 500)"""

    def __init__(self) -> None:
        self.mode = "ok"
        self.installed: set[str] = set()
        self.download_error = False
        self.said: list[dict] = []
        self.forms: list[dict] = []
        self.port, self.server = 0, None
        self.app = FastAPI()
        self.app.get("/health")(self._health)
        self.app.get("/v1/models")(self._list)
        self.app.post("/v1/models/{model:path}")(self._download)
        self.app.post("/v1/audio/speech")(self._speak)
        self.app.post("/v1/audio/speech/timestamps")(self._timestamps)
        self.app.post("/v1/audio/transcriptions")(self._transcribe)

    async def _health(self):
        return JSONResponse({}, status_code=503 if self.mode == "loading" else 200)

    async def _list(self):
        return {"data": [{"id": m, **({"voices": VOICES} if "Kokoro" in m else {})} for m in sorted(self.installed)]}

    async def _download(self, model: str):
        if self.download_error:
            return JSONResponse({"detail": "no route to huggingface.co"}, status_code=500)
        self.installed.add(model)
        return {}

    async def _speak(self, request: Request):
        body = await request.json()
        self.said.append(body)
        if self.mode == "broken":
            return JSONResponse({"detail": "model crashed"}, status_code=500)
        if body["voice"] not in [v["id"] for v in VOICES]:
            return Response(b"", media_type="audio/mpeg")
        return Response(b"AUDIO:" + body["input"].encode() + b"\0" * 400, media_type="audio/mpeg")

    async def _timestamps(self, request: Request):
        data = await (await request.form())["file"].read()
        return [] if data == SILENCE else [{"start": 0, "end": 900}]

    async def _transcribe(self, request: Request):
        form = await request.form()
        data = await form["file"].read()
        self.forms.append({k: v for k, v in form.items() if k != "file"})
        if data == b"not audio":
            return JSONResponse({"detail": "Failed to decode audio."}, status_code=415)
        if data == SILENCE or self.mode == "deaf":
            return {"text": "you."}
        if data.startswith(b"RIFF"):  # a real recording
            return {"text": "What was said."}
        return {"text": data.removeprefix(b"AUDIO:").rstrip(b"\0").decode()}


@pytest.fixture
def server(monkeypatch):
    fake = FakeSpeaches()
    fake.start()
    monkeypatch.setenv("AHQ_SPEECH_URL", fake.url)
    reload_settings()
    yield fake
    fake.stop()


@pytest.fixture
def docker(monkeypatch):
    import httpx

    fake = EmbedDocker()
    monkeypatch.setattr(resources, "docker",
                        lambda: resources.Docker(url="http://docker", transport=httpx.MockTransport(fake.handler)))
    return fake


async def settle() -> None:
    while pending := [t for t in speech._tasks if not t.done()]:
        await asyncio.gather(*pending, return_exceptions=True)


async def deploy(hq, **body) -> dict:
    r = await hq.http.post("/api/speech", json=body)
    assert r.status_code == 202, r.text
    await settle()
    return (await hq.http.get("/api/speech")).json()


async def ready(hq) -> dict:
    await deploy(hq)
    await speech.ensure()
    view = (await hq.http.get("/api/speech")).json()
    assert view["status"] == "ready", view
    return view


# --------------------------------------------------------------------------- the service


async def test_deploy_from_the_ui(hq, docker, server):
    assert (await hq.http.get("/api/speech")).json()["status"] == "off"
    view = await deploy(hq, cpus=2, memory_gb=4)
    assert view["enabled"] and docker.pulls == [speech.IMAGE]
    c = docker.containers[speech.CONTAINER]["body"]
    assert c["NetworkingConfig"]["EndpointsConfig"]["agent-hq_default"]["Aliases"] == ["speech"]
    assert c["HostConfig"]["Mounts"][0]["Source"] == "ahq-speech-models"
    assert c["HostConfig"]["NanoCpus"] == 2_000_000_000 and c["HostConfig"]["Memory"] == 4 * 1024 ** 3
    assert "WHISPER__CPU_THREADS=2" in c["Env"] and "LOG_LEVEL=info" in c["Env"]

    await speech.ensure()  # it's up: downloads both models, then speaks and listens
    view = (await hq.http.get("/api/speech")).json()
    assert view["status"] == "ready" and view["ok_at"] and view["error"] is None
    assert server.installed == {speech.SPEAK_MODEL, "Systran/faster-whisper-base.en"}
    assert [(v["id"], v["name"]) for v in view["voices"]] == [("af_heart", "Heart"), ("bm_george", "George")]
    assert [b["input"] for b in server.said] == [speech.PROBE]

    await speech.ensure()  # working: the next look doesn't speak
    assert len(server.said) == 1
    assert (await hq.http.post("/api/speech/check")).json()["status"] == "ready"
    assert len(server.said) == 2


async def test_another_listening_model_is_downloaded_without_a_new_container(hq, docker, server):
    await ready(hq)
    made = docker.calls.count(("POST", "/containers/create"))
    await deploy(hq, listen_model="Systran/faster-whisper-small.en")
    assert "Systran/faster-whisper-small.en" in server.installed
    assert speech.get_state()["status"] == "ready" and docker.calls.count(("POST", "/containers/create")) == made
    await deploy(hq, listen_model="Systran/faster-whisper-small.en", cpus=8)  # this needs one
    assert docker.containers[speech.CONTAINER]["body"]["HostConfig"]["NanoCpus"] == 8_000_000_000


async def test_bad_settings_and_no_docker_are_refused(hq, server):
    r = await hq.http.post("/api/speech", json={})
    assert r.status_code == 409 and "Docker" in r.json()["detail"]


async def test_bad_settings_are_refused(hq, docker, server):
    for body, word in (({"listen_model": "x/y"}, "listening model"), ({"cpus": 0}, "CPUs"), ({"memory_gb": 1}, "memory")):
        r = await hq.http.post("/api/speech", json=body)
        assert r.status_code == 422 and word in r.json()["detail"]
    assert speech.CONTAINER not in docker.containers


async def test_starting_then_a_failed_download_is_explained(hq, docker, server):
    server.mode = "loading"
    await deploy(hq)
    await speech.ensure()
    assert speech.get_state()["status"] == "starting"
    server.mode, server.download_error = "ok", True
    await speech.ensure()
    st = speech.get_state()
    assert st["status"] == "error" and "huggingface.co" in st["error"] and "no route" in st["error"]
    server.download_error = False
    await speech.ensure()
    assert speech.get_state()["status"] == "ready"


async def test_one_that_speaks_but_hears_nonsense_fails_the_check(hq, docker, server):
    server.mode = "deaf"
    await deploy(hq)
    await speech.ensure()
    st = speech.get_state()
    assert st["status"] == "error" and "but heard 'you.'" in st["error"]


async def test_one_that_stops_answering_is_restarted_after_three_looks(hq, docker, server):
    await ready(hq)
    server.mode = "loading"
    for n in (1, 2):
        await speech.ensure()
        assert speech.get_state()["status"] == "unhealthy" and speech.get_state()["failures"] == n
    await speech.ensure()
    assert speech.get_state()["status"] == "starting"
    assert ("POST", f"/containers/{speech.CONTAINER}/restart") in docker.calls
    server.mode = "ok"
    await speech.ensure()
    assert speech.get_state()["status"] == "ready"


async def test_remove_keeps_the_models_unless_asked(hq, docker, server):
    await ready(hq)
    r = await hq.http.delete("/api/speech")
    assert r.json()["status"] == "off" and speech.CONTAINER not in docker.containers
    assert speech.VOLUME in docker.volumes
    assert (await hq.http.post("/api/speech/say", json={"text": "hi"})).status_code == 409
    await ready(hq)
    await hq.http.delete("/api/speech", params={"remove_models": True})
    assert speech.VOLUME not in docker.volumes


# --------------------------------------------------------------------------- listening


async def test_what_you_say_comes_back_as_text_with_agent_names_as_a_hint(hq, docker, server):
    await hq.agent(name="Hi-Tech", model="fake:x")
    await ready(hq)
    r = await hq.http.post("/api/speech/transcribe", files={"file": ("s.webm", b"AUDIO:Ask Hi-Tech to look", "audio/webm")})
    assert r.status_code == 200 and r.json() == {"text": "Ask Hi-Tech to look"}
    assert "Hi-Tech" in server.forms[-1]["prompt"] and server.forms[-1]["model"] == "Systran/faster-whisper-base.en"


async def test_silence_is_no_words_and_bad_recordings_are_explained(hq, docker, server):
    await ready(hq)
    heard = len(server.forms)

    async def send(data: bytes):
        return await hq.http.post("/api/speech/transcribe", files={"file": ("s.webm", data, "audio/webm")})

    assert (await send(SILENCE)).json() == {"text": ""} and len(server.forms) == heard  # Whisper wasn't asked
    r = await send(b"not audio")
    assert r.status_code == 502 and "format" in r.json()["detail"]
    assert (await send(b"")).status_code == 422
    assert (await send(b"x" * (speech.MAX_AUDIO + 1))).status_code == 413


async def test_voice_needs_to_be_set_up(hq):
    r = await hq.http.post("/api/speech/transcribe", files={"file": ("s.webm", b"x", "audio/webm")})
    assert r.status_code == 409 and "Settings → Voice" in r.json()["detail"]


# --------------------------------------------------------------------------- speaking


async def reply(hq, agent: dict, text: str) -> str:
    t = (await hq.http.post("/api/threads", json={"agent_id": agent["id"]})).json()
    with db.session() as s:
        m = Message(thread_id=t["id"], role=Role.agent, agent_id=agent["id"], content=text)
        s.add(m)
        s.commit()
        return m.id


async def test_a_reply_is_read_in_its_agents_voice(hq, docker, server):
    a = await hq.agent(name="George", model="fake:x", voice="bm_george")
    b = await hq.agent(name="Plain", model="fake:x")
    await ready(hq)
    got = (await hq.http.get(f"/api/speech/messages/{await reply(hq, a, 'All **three** nodes are up.')}")).json()
    assert got == {"voice": "bm_george", "model": "", "parts": ["All three nodes are up."]}
    r = await hq.http.post("/api/speech/say", json={"text": got["parts"][0], "voice": got["voice"]})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/pcm" and b"three nodes" in r.content
    assert r.headers["x-voice"] == "bm_george" and server.said[-1]["response_format"] == "pcm"

    mid = await reply(hq, b, "Fine.")
    assert (await hq.http.get(f"/api/speech/messages/{mid}")).json()["voice"] == "af_heart"
    assert (await hq.http.put("/api/speech/voice", json={"voice": "nobody"})).status_code == 422
    assert (await hq.http.put("/api/speech/voice", json={"voice": "bm_george"})).json()["voice"] == "bm_george"
    assert (await hq.http.get(f"/api/speech/messages/{mid}")).json()["voice"] == "bm_george"
    assert (await hq.http.get("/api/speech/messages/nope")).status_code == 404


async def test_a_voice_that_went_away_falls_back_and_silence_is_an_error(hq, docker, server, monkeypatch):
    await ready(hq)
    r = await hq.http.post("/api/speech/say", json={"text": "hello", "voice": "gone"})
    assert r.status_code == 200 and server.said[-1]["voice"] == "af_heart"
    monkeypatch.setattr(speech, "stock_voice", lambda v=None: "gone")
    r = await hq.http.post("/api/speech/say", json={"text": "hello"})
    assert r.status_code == 502 and "without any sound" in r.json()["detail"]


async def test_a_voice_is_checked_and_exported_with_the_agent(hq):
    r = await hq.http.post("/api/agents", json={"name": "Odd", "model": "fake:x", "voice": "a b/../c"})
    assert r.status_code == 422
    a = await hq.agent(name="Fine", model="fake:x", voice="af_heart")
    assert (await hq.http.get("/api/agents")).json()[0]["voice"] == a["voice"] == "af_heart"


def test_what_a_reply_sounds_like():
    md = """## Backup *status* ✅

All **three** nodes are `healthy`. See [the log](https://pbs.lan:8007/#log "Log") or https://www.example.com/a/b?c=1.

- [x] pve1: ok
- snake_case_name stays, _this_ doesn't
1. First, `zpool status`

```bash
rm -rf /tmp/x
```

| Node | State |
|---|---|
| pve1 | ok |

2 * 3 * 4 is 24

**Sources**

- [A page](https://a.example)
"""
    assert speech.speakable(md).split("\n") == [
        "Backup status.",
        "All three nodes are healthy. See the log or example.com.",
        "pve1: ok.",
        "snake_case_name stays, this doesn't.",
        "1: First, zpool status.",
        "The code is in the chat.",
        "The table is in the chat.",
        "2 * 3 * 4 is 24.",
    ]
    assert speech.speakable("On [Mercury](https://en.wikipedia.org/wiki/Mercury_(planet)) too") == "On Mercury too."
    assert speech.speakable("```\nunclosed code") == "The code is in the chat."
    assert speech.parts("") == [] and speech.parts("---\n\n🎉") == []


def test_replies_are_read_in_short_parts_and_long_ones_cut():
    long = " ".join(f"This is sentence number {i} of a long reply." for i in range(60))
    all_of_it = speech.parts(long)
    assert all_of_it[0] == "This is sentence number 0 of a long reply."  # so sound starts early
    assert all(len(p) <= speech.PART for p in all_of_it) and " ".join(all_of_it) == long
    brief = speech.parts(long, brief=True)
    assert brief[-1].endswith("The rest is in the chat.") and sum(map(len, brief)) < speech.BRIEF + 60
    assert speech.parts("Short.", brief=True) == ["Short."]
    # Never a few words and then a long piece: that one can't be ready in time.
    for text in (long, "Done. " + long, "Done, Mike. I checked it.\n\n- " + "\n- ".join(["pve1 is up, with 41% CPU in use, and its backup is fine"] * 20),
                 "Yes. " + "one clause, " * 60 + "end."):
        sizes = [len(p) for p in speech.parts(text)]
        assert max(sizes) <= speech.PART and all(b <= max(160, 2.5 * a) for a, b in zip(sizes, sizes[1:-1])), sizes
    endless = "word " * 400
    assert all(0 < len(p) <= speech.PART for p in speech.parts(endless))


@pytest.mark.parametrize("piece", ["| a ", "*", "`", "[", "![", "<a", "_a", "](", "- ", "```\n", "a.", "https://", "[a](b"])
def test_no_reply_takes_long_to_make_speakable(piece):
    started = time.process_time()  # this process's own, so a busy machine doesn't matter
    speech.parts(piece * 20_000)
    assert time.process_time() - started < 2


async def test_the_page_may_play_the_sound():
    from app.security_headers import CSP

    assert "; media-src 'self' blob:; " in CSP
