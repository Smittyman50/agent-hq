"""Live listening (app/live_listening.py): a real WebSocket to Agent HQ, and from there to the fake
speech server of test_speech_servers.py."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time

import pytest
import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app import live_listening, speech_servers

from .test_speech_servers import add_server, tts  # noqa: F401  (fixture)

PIECE = b"\x11\x22" * 2400     # 0.1 s
TEXT = "It's a matter of time."


@pytest.fixture
async def site(hq):
    """Agent HQ over real HTTP: its address, and the headers of a signed-in program."""
    srv = uvicorn.Server(uvicorn.Config(hq.app, host="127.0.0.1", port=0, log_level="info", lifespan="off"))
    task = asyncio.create_task(srv.serve())
    while not srv.started:
        await asyncio.sleep(0.02)
    hq.ws = f"ws://127.0.0.1:{srv.servers[0].sockets[0].getsockname()[1]}/ws/speech/listen"
    yield hq
    srv.should_exit = True
    await task


def page(hq, **kw):
    return connect(hq.ws, additional_headers={"Authorization": hq.http.headers["Authorization"]}, **kw)


async def turn_on(hq, tts, **body) -> dict:  # noqa: F811
    tts.live = ["parakeet-live"]
    srv = await add_server(hq, tts, **body)
    r = await hq.http.put("/api/speech/live", json={"server": srv["id"], "model": "parakeet-live"})
    assert r.status_code == 200 and r.json()["live"] == {"server": srv["id"], "model": "parakeet-live"}, r.text
    return srv


async def talk(ws, pieces: int = 3, stop: bool = True) -> list[dict]:
    """Say something and collect the answers, up to the last one."""
    got = []
    with contextlib.suppress(ConnectionClosed):
        for _ in range(pieces):
            await ws.send(PIECE)
        if stop:
            await ws.send(json.dumps({"type": "stop"}))
    async for raw in ws:
        got.append(json.loads(raw))
    return got


async def until(what, seconds: float = 3) -> bool:
    end = time.monotonic() + seconds
    while not what() and time.monotonic() < end:
        await asyncio.sleep(0.02)
    return bool(what())


# --------------------------------------------------------------------------- the model and the choice


async def test_a_live_model_isnt_one_that_speaks_or_takes_recordings(hq, tts):  # noqa: F811
    tts.live, tts.ears = ["parakeet-live"], ["parakeet"]
    srv = await add_server(hq, tts)
    assert srv["listens_live"] == ["parakeet-live"] and srv["listens_with"] == ["parakeet"]
    assert srv["model"] == "qwen3-tts" and srv["recording_for"][0]["models"] == ["qwen3-tts"]
    assert {m["id"]: m.get("live") for m in srv["models"]} == {"parakeet-live": True, "parakeet": False, "qwen3-tts": None}
    r = await hq.http.put("/api/speech/listen", json={"server": srv["id"], "model": "parakeet-live"})
    assert r.status_code == 422
    for model in ("parakeet", "nope"):
        r = await hq.http.put("/api/speech/live", json={"server": srv["id"], "model": model})
        assert r.status_code == 422


async def test_its_off_until_chosen_and_when_its_server_goes(site, tts):  # noqa: F811
    hq = site
    off = {"server": "", "model": ""}
    tts.live = ["parakeet-live"]
    srv = await add_server(hq, tts)
    assert (await hq.http.get("/api/speech")).json()["live"] == off
    async with page(hq) as ws:
        got = await talk(ws)
    assert [m["type"] for m in got] == ["error"] and "off" in got[0]["detail"] and tts.live_seen == 0
    await turn_on_again(hq, srv)
    r = await hq.http.put("/api/speech/live", json={"server": "", "model": ""})
    assert r.json()["live"] == off
    await turn_on_again(hq, srv)
    tts.live = []   # the server lost the model: off, until it has it again
    tts.ears = ["parakeet"]
    await speech_servers.refresh(srv["id"])
    assert (await hq.http.get("/api/speech")).json()["live"] == off
    await hq.http.delete(f"/api/speech/servers/{srv['id']}")
    from app import speech

    assert speech.get_config()["live_on"] == speech.get_config()["live_with"] == ""


async def turn_on_again(hq, srv) -> None:
    r = await hq.http.put("/api/speech/live", json={"server": srv["id"], "model": "parakeet-live"})
    assert r.json()["live"]["server"] == srv["id"]


async def test_a_server_that_only_listens_live_can_be_added(hq, tts):  # noqa: F811
    tts.live, tts.mute = ["parakeet-live"], True
    srv = await add_server(hq, tts)
    assert srv["listens_live"] == ["parakeet-live"] and srv["listens_with"] == [] and srv["voices"] == []
    assert not (await hq.http.get("/api/speech")).json()["can_listen"]   # recordings need something else


# --------------------------------------------------------------------------- talking


async def test_text_comes_while_you_talk(site, tts):  # noqa: F811
    await turn_on(site, tts, api_key="sesame")
    async with page(site) as ws:
        await ws.send(PIECE)
        assert json.loads(await asyncio.wait_for(ws.recv(), 3)) == {"type": "text", "text": "It's a ma"}   # not stopped yet
        got = await talk(ws, 4)
    assert "It's a ma" + "".join(m["text"] for m in got if m["type"] == "text") == TEXT
    assert got[-1] == {"type": "done", "text": TEXT, "by": "parakeet-live on Lab voices"}
    assert tts.live_sound == PIECE * 5
    asked = tts.live_asked
    assert asked["query"] == {"intent": "transcription"} and asked["headers"]["authorization"] == "Bearer sesame"
    assert "origin" not in asked["headers"]
    assert asked["session"] == {"type": "transcription", "audio": {"input": {
        "format": {"type": "audio/pcm", "rate": 24000}, "transcription": {"model": "parakeet-live"}, "turn_detection": None}}}
    assert await until(lambda: tts.live_open == 0)


async def test_nobody_spoke(site, tts):  # noqa: F811
    await turn_on(site, tts)
    tts.live_text = []
    async with page(site) as ws:
        assert await talk(ws) == [{"type": "done", "text": "", "by": "parakeet-live on Lab voices"}]


async def test_another_rate(site, tts):  # noqa: F811
    await turn_on(site, tts)
    site.ws += "?rate=16000"
    async with page(site) as ws:
        assert (await talk(ws))[-1]["type"] == "done"
    assert tts.live_asked["session"]["audio"]["input"]["format"]["rate"] == 16000
    site.ws = site.ws.replace("16000", "44100")
    async with page(site) as ws:
        assert "samples per second" in (await talk(ws))[-1]["detail"]


async def test_leaving_frees_the_model_at_once(site, tts):  # noqa: F811
    await turn_on(site, tts)
    for how in ("close", "abort"):
        ws = await page(site)
        await ws.send(PIECE)
        await ws.recv()
        assert tts.live_open == 1
        if how == "close":
            await ws.close()
        else:
            ws.transport.abort()    # the tab is gone, without a goodbye
        assert await until(lambda: tts.live_open == 0, 1), how


# --------------------------------------------------------------------------- when it doesn't work


@pytest.mark.parametrize("mode, word, rests", [
    ("busy", "busy", False), ("401", "API key", True), ("403", "API key", True), ("404", "too old", True), ("dies", "stopped listening", True)])
async def test_it_says_why_it_stopped(site, tts, mode, word, rests):  # noqa: F811
    await turn_on(site, tts)
    tts.live_mode = mode
    async with page(site) as ws:
        got = await talk(ws)
    assert got[-1]["type"] == "error" and word in got[-1]["detail"], got
    # A failure leaves the live model alone for a while. Being busy isn't one.
    tts.live_mode, seen = "ok", tts.live_seen
    async with page(site) as ws:
        again = (await talk(ws))[-1]
    assert (again["type"], tts.live_seen - seen) == (("error", 0) if rests else ("done", 1))
    # Nothing else on the server is left alone because of it: it may well take the recording.
    assert all(model.endswith("(live)") for _, model in speech_servers._away)


async def test_a_server_that_isnt_there(site, tts):  # noqa: F811
    await turn_on(site, tts)
    tts.stop()
    await asyncio.sleep(0.3)
    async with page(site) as ws:
        got = await talk(ws)
    assert got[-1]["type"] == "error" and "can't reach Lab voices" in got[-1]["detail"]


async def test_limits(site, tts, monkeypatch):  # noqa: F811
    await turn_on(site, tts)

    async def ends(word: str, pieces: int = 3, stop: bool = True) -> None:
        async with page(site) as ws:
            got = await asyncio.wait_for(talk(ws, pieces, stop), 5)
        assert got[-1]["type"] == "error" and word in got[-1]["detail"], got
        assert await until(lambda: tts.live_open == 0)
        speech_servers._away.clear()

    with monkeypatch.context() as m:
        m.setattr(live_listening, "NO_SOUND", 0.3)
        await ends("no more sound", stop=False)
    with monkeypatch.context() as m:
        m.setattr(live_listening, "LONGEST", 0.3)
        await ends("five minutes", stop=False)
    with monkeypatch.context() as m:
        m.setattr(live_listening, "WAITING", 0.15)
        await ends("keep up")
    tts.live_mode = "stuck"
    monkeypatch.setattr(live_listening, "FINISH", 0.3)
    await ends("too long")


async def test_a_dead_server_doesnt_hold_up_anything_else(site, tts):  # noqa: F811
    srv = await turn_on(site, tts)

    async def dead(reader, writer):
        await asyncio.sleep(30)
    silent = await asyncio.start_server(dead, "127.0.0.1", 0)
    from app import db
    from app.models import SpeechServer

    with db.session() as s:
        row = s.get(SpeechServer, srv["id"])
        row.url = f"http://127.0.0.1:{silent.sockets[0].getsockname()[1]}"
        s.add(row)
        s.commit()
    async with page(site) as ws:
        await ws.send(PIECE)
        began = time.monotonic()
        assert (await site.http.get("/api/speech")).status_code == 200
        assert time.monotonic() - began < 1
    silent.close()


# --------------------------------------------------------------------------- who may, and what stays private


async def test_it_needs_a_sign_in_from_this_site(site, tts):  # noqa: F811
    from app import auth

    await turn_on(site, tts)
    with pytest.raises(InvalidStatus):
        await connect(site.ws)
    r = await site.anon.post("/api/auth/login", json={"username": "tester", "password": "correct horse battery"})
    cookie = {"Cookie": f"{auth.COOKIE}={r.cookies[auth.COOKIE]}"}
    with pytest.raises(InvalidStatus):
        await connect(site.ws, additional_headers=cookie, origin="https://elsewhere.example")
    assert tts.live_seen == 0
    async with connect(site.ws, additional_headers=cookie, origin=site.ws.replace("ws:", "http:").partition("/ws/")[0]) as ws:
        assert (await talk(ws))[-1]["type"] == "done"


async def test_nothing_you_say_is_logged_even_at_debug_level(site, tts, caplog):  # noqa: F811
    await turn_on(site, tts, api_key="very-secret")
    tts.live_text = ["Zanzibar", " quartz."]
    names = ("", "uvicorn.error", "websockets", "websockets.server", "agent_hq")
    before = {n: logging.getLogger(n).level for n in names}
    # (The fake server and this test's own client are websockets in the same process: theirs aren't Agent HQ's.)
    mine = logging.getLogger("test.page")
    mine.setLevel(logging.WARNING)
    try:
        for n in names:
            logging.getLogger(n).setLevel(logging.DEBUG)
        logging.getLogger("uvicorn.error").addHandler(caplog.handler)
        async with page(site, logger=mine) as ws:
            assert (await talk(ws))[-1]["text"] == "Zanzibar quartz."
        tts.live_mode = "dies"
        async with page(site, logger=mine) as ws:
            assert (await talk(ws))[-1]["type"] == "error"
    finally:
        logging.getLogger("uvicorn.error").removeHandler(caplog.handler)
        for n, level in before.items():
            logging.getLogger(n).setLevel(level)
    assert "connection is OPEN" in caplog.text      # debug level was on
    for secret in ("Zanzibar", "quartz", "very-secret", "11 22 11 22", "ESIRIhEi"):
        assert secret not in caplog.text, secret
