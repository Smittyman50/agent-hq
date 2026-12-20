"""Files agents send (app/deliveries.py): names never repeat in a conversation, many loose
files become one zip, and programs that don't start go back to the agent.

Regression (2026-12-16): Hi-Tech sent a game as six loose files, then its fix as a zip with
the same name as the one before, and the game didn't start on Windows.
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

import pytest
from pydantic_ai import ModelResponse, TextPart, ToolCallPart

from app import attachments as att
from app import deliveries as dl
from app.config import settings
from app.models import Role

from .conftest import SCRIPTS, _tool_returns

WB_DIR = Path(__file__).resolve().parents[2] / "workbench"


@pytest.fixture
async def chat(hq):
    """send(name, data, job) as an agent in one conversation; show(job) puts its files on a message."""
    a = await hq.agent(name="Hi-Tech", model="fake:echo")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "Build me a game")
    msg = hq.messages(t["id"])[0]

    class Chat:
        id = t["id"]

        def send(self, name, data=b"", job="job1", path="", **kw):
            data = data.encode() if isinstance(data, str) else data
            return dl.deliver(t["id"], name, data or name.encode(), source="workbench", agent_id=a["id"],
                              job_id=job, path=path, **kw)

        def show(self, job):
            att.link([x.id for x in att.made_by_job(job)], msg.id)

        def names(self, job):
            return sorted(x.name for x in att.made_by_job(job))

    return Chat()


def inside(a) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(a.data)) as z:
        return {n: z.read(n) for n in z.namelist()}


# ---- names


@pytest.mark.parametrize("name,taken,want", [
    ("game.zip", [], "game.zip"),
    ("game.zip", ["game.zip"], "game-v2.zip"),
    ("Game.ZIP", ["game.zip"], "Game-v2.ZIP"),
    ("game.zip", ["game.zip", "game-v2.zip"], "game-v3.zip"),
    ("game-v2.zip", ["game.zip", "game-v2.zip"], "game-v3.zip"),
    ("game.tar.gz", ["game.zip"], "game-v2.tar.gz"),  # the same thing, packed another way
    ("notes.md", ["notes.txt"], "notes.md"),
    ("Makefile", ["makefile"], "Makefile-v2"),
    (".env", [".env"], ".env-v2"),
])
def test_unique_name(name, taken, want):
    assert dl.unique_name(name, {dl._key(t) for t in taken}) == want


async def test_a_later_version_gets_its_own_name(chat):
    assert chat.send("galactica.zip", b"v1").att.name == "galactica.zip"
    chat.show("job1")
    d = chat.send("galactica.zip", b"v2", job="job2")
    assert d.att.name == "galactica-v2.zip" and "renamed from galactica.zip" in d.result()["note"]
    d = chat.send("galactica.zip", b"v2b", job="job2")  # another try before the reply is out
    assert d.att.name == "galactica-v2.zip" and [g.name for g in d.replaced] == ["galactica-v2.zip"]
    assert chat.names("job2") == ["galactica-v2.zip"]
    chat.show("job2")
    assert chat.send("galactica.zip", b"v3", job="job3").att.name == "galactica-v3.zip"


async def test_the_same_bytes_are_not_a_new_version(chat):
    first = chat.send("galactica.zip", b"v1").att
    chat.show("job1")
    d = chat.send("galactica-fixed.zip", b"v1", job="job2")
    r = d.result()
    assert r["attached"] is False and r["name"] == "galactica.zip" and r["attachment"] == att.ref(first.id)
    assert "byte for byte" in r["note"] and chat.names("job2") == []


async def test_your_own_files_keep_out_of_it(hq, chat):
    """An agent may hand back your hosts.csv, edited, under its name."""
    att.store(chat.id, "hosts.csv", b"a", source="user")
    assert chat.send("hosts.csv", b"a,b").att.name == "hosts.csv"


# ---- one copy per run (what supersede did)


async def test_sent_again_in_the_same_run_replaces(chat):
    chat.send("tetris.tar.gz", b"v1")
    d = chat.send("tetris.tar.gz", b"v2")
    assert [g.name for g in d.replaced] == ["tetris.tar.gz"] and "replaces" in d.result()["note"]
    d = chat.send("tetris.zip", b"v3")  # another archive of the same thing
    assert [g.name for g in d.replaced] == ["tetris.tar.gz"] and d.att.name == "tetris.zip"
    d = chat.send("final.zip", b"v3")  # the same bytes under another name
    assert [g.name for g in d.replaced] == ["tetris.zip"]
    assert chat.names("job1") == ["final.zip"]


async def test_one_name_in_two_folders_is_two_files(chat):
    chat.send("__init__.py", "x=1", path="game/a/__init__.py")
    d = chat.send("__init__.py", "x=1", path="game/b/__init__.py")
    assert d.replaced == [] and chat.names("job1") == ["__init__-v2.py", "__init__.py"]
    d = chat.send("main.py", "import a", path="game/main.py")
    assert inside(d.att) == {"a/__init__.py": b"x=1", "b/__init__.py": b"x=1", "main.py": b"import a"}


# ---- bundling


async def test_more_than_two_files_become_one_zip(chat):
    for f in ("main.go", "go.mod"):
        assert not chat.send(f, path=f"galactica/{f}").bundled
    assert chat.names("job1") == ["go.mod", "main.go"]  # a couple stay as they are
    d = chat.send("README.md", path=f"/work/chats/{chat.id}/galactica/README.md")
    assert d.att.name == "galactica.zip" and chat.names("job1") == ["galactica.zip"]
    assert "Mention only the zip" in d.result()["note"]
    for f in ("selftest.go", "input_windows.go", "input_posix.go"):
        d = chat.send(f, path=f"galactica/{f}")
    assert len(inside(d.att)) == 6 and dl.count("job1") == 6 and chat.names("job1") == ["galactica.zip"]
    d = chat.send("main.go", "package main // fixed", path="galactica/main.go")
    assert inside(d.att)["main.go"] == b"package main // fixed" and len(inside(d.att)) == 6
    assert att.summary(d.att)["contents"][0] == "README.md"


async def test_the_zip_gets_its_own_name_too(chat):
    chat.send("galactica.zip", b"v1")
    chat.show("job1")
    for f in ("a.go", "b.go", "c.go"):
        d = chat.send(f, path=f"galactica/{f}", job="job2")
    assert d.att.name == "galactica-v2.zip"


async def test_a_file_sent_before_keeps_its_name_inside_the_zip(chat):
    chat.send("main.py", "one", path="g/main.py")
    chat.show("job1")
    assert chat.send("main.py", "two", path="g/main.py", job="job2").att.name == "main-v2.py"
    chat.send("a.py", path="g/a.py", job="job2")
    d = chat.send("b.py", path="g/b.py", job="job2")
    assert set(inside(d.att)) == {"main.py", "a.py", "b.py"}


async def test_pictures_and_archives_stay_out(chat, monkeypatch):
    from .test_attachments import png

    shots = [png((i, 0, 0)) for i in range(4)]
    for i, s in enumerate(shots):
        chat.send(f"chart{i}.png", s)
    chat.send("app.zip", b"z")
    chat.send("a.md"), chat.send("b.md")
    assert len(chat.names("job1")) == 7  # four charts, an archive and two notes
    d = chat.send("c.md")
    assert sorted(inside(d.att)) == ["a.md", "b.md", "c.md"]  # notes don't need the charts
    d = chat.send("index.html", "<img src=chart0.png>")
    assert "chart0.png" in inside(d.att) and "chart0.png" in chat.names("job1")  # a page does


async def test_bundling_can_be_turned_off_and_respects_the_size_limit(chat, monkeypatch):
    monkeypatch.setattr(settings, "bundle_files", 0)
    for f in "abcd":
        chat.send(f + ".md")
    assert len(chat.names("job1")) == 4
    monkeypatch.setattr(settings, "bundle_files", 2)
    monkeypatch.setattr(settings, "attachment_max_bytes", 60)
    for f in "abcd":
        chat.send(f + ".md", f"{f} two", job="job2")
    assert len(chat.names("job2")) == 4  # the zip would be too big: nothing is lost


def test_what_the_zip_is_called():
    assert dl.bundle_name(["galactica/a.go", "galactica/cmd/b.go"], "x") == "galactica"
    assert dl.bundle_name(["out/a.md", "out/b.md"], "UPS report, May!") == "ups-report-may"
    assert dl.bundle_name(["a.md", "b/c.md"], "") == "files"


# ---- the launch check, end to end


BROKEN = "def main():\n    raise SystemExit('input error: invalid console handle')\nif __name__ == '__main__':\n    main()\n"
FIXED = "def main():\n    print('hello')\nif __name__ == '__main__':\n    main()\n"
TRIES: dict[str, list] = {}


def _builder(fixes: bool):
    """Writes a program that doesn't start and sends it; fixes it when it's sent back, or just
    sends it again."""
    def run(messages, info):
        tools = {t.name for t in info.function_tools}
        write = next(t for t in tools if t.endswith("write_file"))
        returns = _tool_returns(messages)[::-1]  # oldest first
        sent = [r.content for r in returns if r.tool_name == "send_from_workbench"]
        TRIES["fixes" if fixes else "stubborn"] = sent
        wrote = [r for r in returns if r.tool_name == write]
        if not wrote:
            return ModelResponse(parts=[ToolCallPart(write, {"path": "game.py", "content": BROKEN})])
        if sent and sent[-1].get("attached"):
            return ModelResponse(parts=[TextPart("not testable, here it is")])
        if sent and fixes and len(wrote) == 1:
            return ModelResponse(parts=[ToolCallPart(write, {"path": "game.py", "content": FIXED})])
        return ModelResponse(parts=[ToolCallPart("send_from_workbench", {"path": "game.py"})])
    return run


def straight(messages, info):
    made = [r.content for r in _tool_returns(messages) if r.tool_name == "create_file"]
    if not made:
        return ModelResponse(parts=[ToolCallPart("create_file", {"name": "game.py", "content": BROKEN})])
    return ModelResponse(parts=[TextPart(f"got {made[0]}")])


SCRIPTS.update({"dl-fixes": _builder(True), "dl-stubborn": _builder(False), "dl-straight": straight})


@pytest.fixture
async def bench(hq, tmp_path):
    await hq.start_worker()
    launch = ("import sys; sys.path.insert(0, %r); import workbench_mcp as w; "
              "w.WORK.mkdir(parents=True, exist_ok=True); w.ensure_venv(); w.mcp.run()") % str(WB_DIR)
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": "bench", "transport": "stdio", "command": sys.executable, "args": ["-c", launch],
        "env": {"WORKBENCH_DIR": str(tmp_path / "bench"), "WORKBENCH_LAUNCH_SECONDS": "3"}})).json()

    async def run(script: str, mode: str):
        a = await hq.agent(name="Hi-Tech", model=f"fake:{script}", tool_server_ids=[srv["id"]], launch_check=mode)
        assert a["launch_check"] == mode
        t = await hq.thread(a["id"])
        await hq.say(t["id"], "Build me a game")
        (reply,) = await hq.wait_agent_replies(t["id"], 1, timeout=90)
        msg = next(m for m in hq.messages(t["id"]) if m.role == Role.agent)
        return reply, msg.meta.get("attachments") or []
    return run


async def test_block_sends_a_broken_program_back_until_it_starts(bench):
    _, (sent,) = await bench("dl-fixes", "block")
    first, second = TRIES["fixes"]
    assert first["attached"] is False and "exit code 1" in first["error"]
    assert "invalid console handle" in first["output"]["Linux"]
    assert second["attached"] and sent["launch"]["status"] == "passed" and sent["name"] == "game.py"


async def test_after_three_tries_it_goes_through_marked(bench):
    _, (sent,) = await bench("dl-stubborn", "block")
    assert [t["attached"] for t in TRIES["stubborn"]] == [False, False, False, True]
    assert sent["launch"]["status"] == "failed" and "Failed launch check" in TRIES["stubborn"][-1]["note"]


async def test_flag_sends_it_marked(bench):
    _, (sent,) = await bench("dl-stubborn", "flag")
    assert len(TRIES["stubborn"]) == 1 and sent["launch"]["status"] == "failed"


async def test_off_checks_nothing(bench):
    _, (sent,) = await bench("dl-stubborn", "off")
    assert sent["launch"] is None


async def test_create_file_is_no_way_around_it(bench):
    reply, files = await bench("dl-straight", "block")
    assert files == [] and "send_from_workbench" in reply


async def test_the_setting_rests_without_a_workbench(hq):
    """Its workbench was taken away: the page hides the setting, so it mustn't go on refusing
    files with advice to use a workbench the agent doesn't have."""
    await hq.start_worker()
    web = (await hq.http.post("/api/tool-servers", json={"name": "web", "transport": "stdio", "command": sys.executable,
           "args": [str(Path(__file__).parent / "demo_mcp_server.py")]})).json()
    a = await hq.agent(name="Hi-Tech", model="fake:dl-straight", tool_server_ids=[web["id"]], launch_check="block")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "Write me a script")
    await hq.wait_agent_replies(t["id"], 1, timeout=60)
    (sent,) = next(m for m in hq.messages(t["id"]) if m.role == Role.agent).meta["attachments"]
    assert sent["name"] == "game.py" and sent["launch"] is None


async def test_flag_marks_what_create_file_wrote(bench):
    _, (sent,) = await bench("dl-straight", "flag")
    assert sent["launch"]["status"] == "unchecked"


async def test_the_setting_is_checked(hq):
    r = await hq.http.post("/api/agents", json={"name": "Odd", "model": "fake:echo", "launch_check": "maybe"})
    assert r.status_code == 422 and "launch_check" in r.text
    assert (await hq.agent(name="Plain", model="fake:echo"))["launch_check"] == "off"


async def test_a_check_that_cannot_run_never_blocks(monkeypatch):
    async def broken(*a, **k):
        raise RuntimeError("Unknown tool: 'ahq_launch_check'")
    monkeypatch.setattr(att, "_call", broken)
    r = await dl.launch_check(None, "a.py", None)
    assert r["status"] == "unchecked" and "Recreate" in r["detail"]


async def test_the_check_shows_in_the_trace(monkeypatch):
    """Regression (2026-12-16): nothing in Phoenix said that the check had run."""
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from app import telemetry

    out, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(out))
    monkeypatch.setattr(telemetry.trace, "get_tracer", lambda *a, **k: provider.get_tracer("t"))

    async def call(*a, **k):
        return {"status": "failed", "program": "g", "targets": [
            {"target": "Windows", "status": "failed", "detail": "stopped with exit code 1", "output": "boom"}]}
    monkeypatch.setattr(att, "_call", call)
    await dl.launch_check(None, "out/g.zip", None)
    (span,) = out.get_finished_spans()
    assert span.name == "launch check" and span.attributes["agent_hq.launch_status"] == "failed"
    assert "Windows: failed, stopped with exit code 1" in span.attributes["output.value"]
    assert not span.status.is_ok


def test_a_workbench_call_may_take_as_long_as_the_workbench_allows(monkeypatch):
    from app import runtime as rt
    from app.models import ToolServer

    monkeypatch.setattr(rt, "MCPToolset", lambda *a, **kw: kw)
    assert rt.mcp_toolset(ToolServer(name="w", url="http://workbench-1:8770/mcp"))["read_timeout"] > 1800
    assert "read_timeout" not in rt.mcp_toolset(ToolServer(name="web", url="http://webreader:8780/mcp"))


STILL = {"status": "still", "program": "g", "targets": [
    {"target": "Linux", "status": "still", "detail": "started, but opened no window", "output": ""}]}


async def test_a_frozen_window_goes_back_once(hq, chat):
    r = hq.broker.r
    assert await dl.refuse(r, "jobA", "run:1", "still") and await dl.refuse(r, "jobA", "run:1", "still")  # one response
    assert not await dl.refuse(r, "jobA", "run:2", "still")  # sent again: it's meant to be still
    assert await dl.refuse(r, "jobA", "run:3")               # a failure is counted apart
    back = dl.refusal("g.zip", STILL)
    assert back["attached"] is False and "looks frozen" in back["error"] and "just send it again" in back["next"]
    note = chat.send("g.zip", b"z", launch=STILL).result()["note"]
    assert "Starts, but nothing moves" in note
    assert dl.worst([{"status": "passed"}, STILL, {"status": "unchecked"}]) is STILL


async def test_a_program_worked_with_keys_goes_back_once(hq):
    """Whatever it is: starting says nothing about its controls (seen 2026-12-19)."""
    launch = {"status": "passed", "program": "menu.py", "untried": True,
              "targets": [{"target": "Linux", "status": "passed", "detail": "started and kept running", "output": ""}]}
    assert dl.problem(launch) == "untried" and dl.problem({**launch, "untried": False}) == "" and dl.problem(None) == ""
    assert "try_in_terminal" in dl.refusal("menu.py", launch)["next"]
    r = hq.runtime.broker.r
    assert await dl.refuse(r, "j1", "run:1", "untried") and not await dl.refuse(r, "j1", "run:2", "untried")
    assert await dl.refuse(r, "j1", "run:3", "failed")  # counted apart
