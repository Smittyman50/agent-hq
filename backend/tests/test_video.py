"""Watching videos (app/video.py): what's sent, which agents can, and the watch_video tool,
against a stand-in for an OpenAI-compatible server that takes video."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from PIL import Image
from pydantic_ai import ModelResponse, TextPart, ToolCallPart

from app import attachments as att
from app import context, video
from app.models import AgentDef, ModelProvider

from .conftest import SCRIPTS
from .test_attachments import IDS, _returns, png, send, upload

COLOURS = ("red", "lime", "blue", "yellow")


def film(seconds: int = 4, fmt: str = "mp4", codec: str = "libx264", size=(160, 120), rate: int = 10) -> bytes:
    """Each second a colour of its own."""
    return _in_its_own_process("film", b"", seconds, fmt, codec, size, rate)


def gif() -> bytes:
    buf = io.BytesIO()
    first, *rest = [Image.new("RGB", (60, 40), c) for c in COLOURS]
    first.save(buf, format="GIF", save_all=True, append_images=rest, duration=500, loop=0)
    return buf.getvalue()


def colours(data: bytes) -> list[str]:
    """What the clip shows, in order."""
    return json.loads(_in_its_own_process("colours", data))


# Like the app, the tests never load FFmpeg into this process: it can hang a program started
# later, in any other test (see app/video_file.py).
MAKER = '''
import io, json, sys
import av
from PIL import Image
what, args = sys.argv[1], json.loads(sys.argv[2])
if what == "film":
    seconds, fmt, codec, size, rate = args
    buf = io.BytesIO()
    with av.open(buf, "w", format=fmt) as out:
        s = out.add_stream(codec, rate=rate)
        s.codec_context.width, s.codec_context.height, s.codec_context.pix_fmt = *size, "yuv420p"
        for i in range(seconds * rate):
            colour = ("red", "lime", "blue", "yellow")[i // rate % 4]
            out.mux(s.encode(av.VideoFrame.from_image(Image.new("RGB", size, colour))))
        out.mux(s.encode(None))
    sys.stdout.buffer.write(buf.getvalue())
else:
    seen = []
    with av.open(io.BytesIO(sys.stdin.buffer.read())) as box:
        for f in box.decode(video=0):
            r, g, b = f.to_image().getpixel((5, 5))
            name = "yellow" if r > 128 and g > 128 else "red" if r > 128 else "lime" if g > 128 else "blue"
            if not seen or seen[-1] != name:
                seen.append(name)
    print(json.dumps(seen))
'''


def _in_its_own_process(what: str, data: bytes, *args) -> bytes:
    return subprocess.run([sys.executable, "-c", MAKER, what, json.dumps(args)], input=data, capture_output=True,
                          check=True).stdout


# -- the clip ---------------------------------------------------------------------------------


@pytest.mark.parametrize("fmt,codec,mime", [("mp4", "libx264", "video/mp4"), ("webm", "libvpx-vp9", "video/webm")])
def test_a_usual_video_goes_as_it_is(fmt, codec, mime):
    data = film(40, fmt=fmt, codec=codec, rate=4)
    c = video.clip(data)
    assert c.data == data and c.mime == mime and round(c.total) == 40 and c.slow == 1


def test_a_short_one_is_slowed_down_and_its_times_put_right():
    """2026-12-20: at two frames a second, what changed every half second was told wrong."""
    c = video.clip(film(8), 2.0, 6.0)
    assert c.slow == 4 and 15.5 < video.info(c.data).seconds < 16.5 and colours(c.data) == ["blue", "yellow", "red", "lime"]
    assert video.clip(film(20)).slow == 2
    assert video.real_times("Red at [0], blue at [ 6.0 s ], item [3] done", c) == ("Red at 2.0 s, blue at 3.5 s, item 2.8 s done", True)
    assert video.real_times("It stays red.", c) == ("It stays red.", False)
    late = video.Clip(b"", "", 80, 90, 100, 4)
    assert video.real_times("[10]", late)[0] == "1:22.5"


@pytest.mark.parametrize("fmt,codec", [("mov", "libx264"), ("matroska", "libx264"), ("avi", "mpeg4")])
def test_other_kinds_are_rewritten(fmt, codec):
    data = film(40, fmt, codec)
    c = video.clip(data)
    assert c.data != data and c.mime == "video/mp4" and colours(c.data)[:4] == list(COLOURS)
    assert 39 < video.info(c.data).seconds < 41


def test_an_animated_gif_is_watched_whole():
    c = video.clip(gif())
    assert colours(c.data) == list(COLOURS) and 1.5 <= video.info(c.data).seconds / c.slow <= 2.3


def test_part_of_a_video():
    c = video.clip(film(8), 1.0, 3.0)
    assert colours(c.data) == ["lime", "blue"] and (c.start, c.end, round(c.total)) == (1.0, 3.0, 8)
    assert colours(video.clip(film(4), 3.0).data) == ["yellow"]  # to the end


def test_a_big_one_is_made_smaller():
    c = video.clip(film(2, size=(1920, 1080)), 0.5)
    assert (video.info(c.data).width, video.info(c.data).height) == (1280, 720)


def test_a_long_one_stops_at_the_limit(monkeypatch):
    monkeypatch.setattr(video, "MAX_SECONDS", 2)
    c = video.clip(film(4))
    assert c.end == 2 and colours(c.data) == ["red", "lime"]


def test_what_cant_be_watched_is_said():
    for data, start, end, why in ((b"not a video" * 50, None, None, "isn't a video"), (png(), None, None, "no video"),
                                  (film(4), 9, None, "only 0:04 long"), (film(4), 3, 2, "end has to come after")):
        with pytest.raises(video.VideoError, match=why):
            video.clip(data, start, end)


def test_ffmpeg_stays_out_of_this_process():
    """2026-12-20: loaded here, it hung a program started later, for good."""
    video.clip(film(4), 1.0)
    assert "av" not in sys.modules


def test_one_that_takes_too_long_is_given_up(monkeypatch):
    data = film(4)
    monkeypatch.setattr(video, "TIMEOUT", 0.01)
    with pytest.raises(video.VideoError, match="too long"):
        video.clip(data)


def test_times():
    assert [video.seconds_of(x) for x in ("", None, "90", "90s", "1:30", "1:00:05", 2.5)] == [None, None, 90, 90, 90, 3605, 2.5]
    with pytest.raises(video.VideoError):
        video.seconds_of("halfway")
    assert video.clock(95) == "1:35" and video.clock(3725) == "1:02:05"


# -- which agents can, and the tool ------------------------------------------------------------


class Server(ThreadingHTTPServer):
    """Lists one model that takes video and one that doesn't, and keeps what it was asked."""

    def __init__(self) -> None:
        self.asked: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def reply(self, body: bytes, kind: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                takes = {"eyes": ["text", "image", "video"], "stills": ["text", "image"]}
                self.reply(json.dumps({"data": [{"id": k, "architecture": {"input_modalities": v}} for k, v in takes.items()]
                                       + [{"id": "silent"}]}).encode(), "application/json")

            def do_POST(self):
                outer.asked.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                chunk = {"id": "1", "object": "chat.completion.chunk", "created": 1, "model": "eyes", "choices": [
                    {"index": 0, "delta": {"role": "assistant", "content": "It turns blue at [4]."}, "finish_reason": "stop"}]}
                self.reply(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode(), "text/event-stream")

        super().__init__(("127.0.0.1", 0), Handler)


@pytest.fixture
def server():
    s = Server()
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield s
    s.shutdown()
    s.server_close()


async def provider(hq, server) -> str:
    r = await hq.http.post("/api/providers", json={"name": "Local", "kind": "openai_compatible",
                                                   "base_url": f"http://127.0.0.1:{server.server_port}/v1"})
    return r.json()["id"]


async def test_the_model_list_says_who_can_watch(hq, server):
    pid = await provider(hq, server)

    def agent(**kw) -> AgentDef:
        return AgentDef(name="A", **kw)
    assert await video.watcher(agent(provider_id=pid, model="eyes")) == (pid, "eyes")
    assert await video.watcher(agent(model="fake:x", vision_provider_id=pid, vision_model="eyes")) == (pid, "eyes")
    assert await video.watcher(agent(provider_id=pid, model="eyes", vision_provider_id=pid, vision_model="stills")) == (pid, "eyes")
    for model in ("stills", "silent", "gone"):
        assert await video.watcher(agent(provider_id=pid, model=model)) is None
    assert await video.watcher(agent(model="fake:x")) is None


async def test_the_answer_is_kept_while_the_server_is_away(monkeypatch):
    p = ModelProvider(id="away", name="x", kind="openai_compatible", base_url="http://127.0.0.1:9/v1")
    monkeypatch.setitem(context._inputs, ("away", "eyes"), frozenset({"video"}))
    assert "video" in await context.model_inputs(p, "eyes")


def viewer(messages, info):
    """Watches the attached video, then reports what it was told."""
    SEEN["tools"] = [t.name for t in info.function_tools]
    if "watch_video" not in SEEN["tools"]:
        return ModelResponse(parts=[TextPart("can't")])
    if got := _returns(messages, "watch_video"):
        return ModelResponse(parts=[TextPart(json.dumps(got[0].content))])
    prompt = next(str(p.content) for m in reversed(messages) for p in m.parts if p.part_kind == "user-prompt")
    SEEN["prompt"] = prompt
    return ModelResponse(parts=[ToolCallPart("watch_video", {"file": f"{IDS.findall(prompt)[0]}", "question": "What happens?", **ARGS})])


SEEN: dict = {}
ARGS: dict = {}
SCRIPTS["viewer"] = viewer


@pytest.mark.parametrize("args,watched", [({}, "0:00 to 0:04 of 0:04"), ({"start": "0:01", "end": "3"}, "0:01 to 0:03 of 0:04")])
async def test_an_agent_watches_an_attached_video(hq, server, args, watched):
    ARGS.clear()
    ARGS.update(args)
    await hq.start_worker()
    a = await hq.agent(name="Scout", model="fake:viewer", vision_provider_id=await provider(hq, server), vision_model="eyes")
    t = await hq.thread(a["id"])
    (up,) = await upload(hq, t["id"], ("door.mp4", film(), "video/mp4"))
    assert (up["kind"], up["width"], up["height"]) == ("video", 160, 120)
    await send(hq, t["id"], "What happens at the door?", [up["id"]])
    (reply,) = await hq.wait_agent_replies(t["id"], 1)
    said = json.loads(reply)
    assert said["answer"] == f"It turns blue at {2 if args else 1}.0 s." and said["watched"] == watched
    assert said["note"].startswith("It was shown 4 times slower: go by the times given")
    assert "door.mp4 (video" in SEEN["prompt"] and "0:04 long" in SEEN["prompt"]
    (asked,) = server.asked  # one request of its own; the agent's conversation never has the video
    part = next(p for p in asked["messages"][-1]["content"] if p["type"] == "video_url")
    head, _, b64 = part["video_url"]["url"].partition(",")
    assert head == "data:video/mp4;base64"
    assert colours(base64.b64decode(b64)) == (["lime", "blue"] if args else list(COLOURS))
    assert (await hq.http.get(f"/api/agents/{a['id']}/context")).json()["video_model"] == "eyes"


async def test_an_agent_without_such_a_model_has_no_tool(hq, server):
    await hq.start_worker()
    a = await hq.agent(name="Scout", model="fake:viewer", vision_provider_id=await provider(hq, server), vision_model="stills")
    t = await hq.thread(a["id"])
    (up,) = await upload(hq, t["id"], ("door.mp4", film(), "video/mp4"))
    await send(hq, t["id"], "What happens?", [up["id"]])
    assert await hq.wait_agent_replies(t["id"], 1) == ["can't"] and "watch_video" not in SEEN["tools"]
    assert (await hq.http.get(f"/api/agents/{a['id']}/context")).json()["video_model"] is None


async def test_other_tools_point_to_it(hq):
    a = await hq.agent(name="Scout")
    t = await hq.thread(a["id"])
    row = att.store(t["id"], "clip.mov", film(fmt="mov"), mime="video/quicktime")
    assert row.kind == "video" and "watch_video" in att.read_text(row)["error"]
    with pytest.raises(att.AttachmentError, match="watch_video"):
        att.picture("clip.mov", row.data)
    assert att.store(t["id"], "fake.mp4", b"\x00\x01" * 400).kind == "file"  # only called one
