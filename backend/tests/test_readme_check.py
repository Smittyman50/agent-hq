"""A README an agent sends has to match the files that come with it (app/readme_check.py).

Regression (2026-12-19): a game in Rust came as an .exe and a README with full instructions for
compiling it, and none of the source.
"""

from __future__ import annotations

import io
import tarfile
import zipfile

import pytest
from pydantic_ai import ModelResponse, TextPart, ToolCallPart

from app import attachments as att
from app import readme_check as rc
from app.models import Role

from .conftest import SCRIPTS, _tool_returns

BUILD = "# Pac-Man\n\n## Build\n\n```powershell\ngit clone <repo-url>\ncargo build --release\n.\\target\\release\\pacman.exe\n```\n"
PLAY = "# Pac-Man\n\nDouble-click `pacman.exe` to play. Arrow keys move.\n"
CARGO = {"Cargo.toml", "src/main.rs"}


def sent(*files, programs=()):
    return rc.Sent(names={rc._base(f) for f in files}, programs=list(programs), company=True)


def zipped(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in files.items():
            z.writestr(name, text)
    return buf.getvalue()


# ---- what doesn't match


@pytest.mark.parametrize("text,files,programs,want", [
    (BUILD, ["pacman.exe"], ["pacman.exe"], "Cargo.toml wasn't sent"),
    (BUILD, ["pacman.exe", *CARGO], ["pacman.exe"], "never says that the ready-built pacman.exe"),
    ("Install Rust, then run `cargo run`.", ["notes.txt"], [], "Cargo.toml wasn't sent"),
    ("# Game\n## Compiling from source\nInstall Rust and compile the crate.", ["game.exe"], ["game.exe"], "no project"),
    ("```\ngo build ./...\n```", ["game.exe"], ["game.exe"], "go.mod wasn't sent"),
    ("```\nnpm install\nnpm start\n```", ["index.html"], [], "package.json wasn't sent"),
    ("```\npip install -r requirements.txt\npython game.py\n```", ["game.py"], [], "requirements.txt, which wasn't sent"),
    ("```\n$ python main.py\n```", ["game.py"], [], "main.py, which wasn't sent"),
    ("Double-click **start.bat** to begin.", ["game.exe"], ["game.exe"], "start.bat, which wasn't sent"),
])
def test_what_does_not_match(text, files, programs, want):
    assert want in "; ".join(rc.problems(text, sent(*files, programs=programs)))


@pytest.mark.parametrize("text,files,programs", [
    (PLAY, ["pacman.exe"], ["pacman.exe"]),
    (PLAY, ["pacman-v2.exe"], ["pacman-v2.exe"]),                 # Agent HQ renamed it, not the agent
    (BUILD, [*CARGO], []),                                        # the source, with its build steps
    (PLAY + BUILD, [*CARGO, "pacman.exe"], ["pacman.exe"]),       # both, and it says so
    ("```\ngit clone https://github.com/acme/tool.git\ncd tool\nmake\n```", ["notes.txt"], []),
    ("```\ngo install github.com/acme/tool@latest\nnpm install -g tool\npip install requests\n```", ["a.txt"], []),
    ("```\npython -m venv .venv\n.\\.venv\\Scripts\\activate\npython game.py --level 2\n```", ["game.py"], []),
    ("```\ncp config.example.toml config.toml\n./run.sh config.toml\n```", ["run.sh", "config.example.toml"], []),
    ("Scores are kept in `scores.json`, made when a game ends.", ["game.exe"], ["game.exe"]),
    ("```\n./pacman\n```", ["pacman.exe"], ["pacman.exe"]),
    ("Run `python <script>.py`, then make sure to open a window.", ["game.py"], []),
    ("The building blocks of the maze are drawn at start.", ["game.exe"], ["game.exe"]),
    ("```\npowershell.exe -File run.ps1\n```", ["run.ps1"], []),
])
def test_what_matches(text, files, programs):
    assert rc.problems(text, sent(*files, programs=programs)) == []


@pytest.mark.parametrize("name,want", [("README.md", True), ("readme.txt", True), ("README", True), ("README-v2.md", True),
                                       ("docs/README.md", True), ("readme_check.py", False), ("notes.md", False)])
def test_what_is_a_readme(name, want):
    assert rc.is_readme(name) is want


# ---- in a conversation


@pytest.fixture
async def chat(hq):
    a = await hq.agent(name="Coder", model="fake:echo")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "Build me a game")
    msg = hq.messages(t["id"])[0]

    class Chat:
        id = t["id"]

        def send(self, name, data, job="job1", source="agent"):
            return att.store(t["id"], name, data if isinstance(data, bytes) else data.encode(), source=source,
                             job_id=None if source == "user" else job)

        def show(self, job):
            att.link([x.id for x in att.made_by_job(job)], msg.id)

        def problems(self, job="job1"):
            found = rc.check(t["id"], job)
            return found[0] if found else {}

    return Chat()


async def test_files_sent_loose(chat):
    chat.send("pacman.exe", b"MZ1")
    chat.send("README.md", BUILD)
    assert list(chat.problems()) == ["README.md"]
    told = rc.nudge(chat.id, "job1")
    assert "Cargo.toml wasn't sent" in told and "This run sends: pacman.exe; README.md" in told


async def test_a_readme_inside_an_archive(chat):
    chat.send("bad.zip", zipped({"pacman/README.md": BUILD, "pacman/pacman.exe": "MZ"}))
    chat.send("good.zip", zipped({"g/README.md": PLAY, "g/pacman.exe": "MZ", "g/node_modules/x/README.md": "`npm start`"}),
              job="job2")
    assert list(chat.problems()) == ["bad.zip: pacman/README.md"]
    assert chat.problems("job2") == {}
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        info = tarfile.TarInfo("g/README.md")
        info.size = len(b"`make`")
        t.addfile(info, io.BytesIO(b"`make`"))
        t.addfile(tarfile.TarInfo("g/main.c"), io.BytesIO())
    chat.send("c.tar.gz", buf.getvalue(), job="job3")
    assert "Makefile wasn't sent" in str(chat.problems("job3"))


async def test_the_rest_of_the_conversation_counts(chat):
    chat.send("pacman.exe", b"MZ1")
    chat.show("job1")
    chat.send("README.md", BUILD, job="job2")  # a README for the program sent before
    assert chat.problems("job2")
    chat.send("source.zip", zipped({"Cargo.toml": "[package]"}), source="user")
    assert chat.problems("job2") == {}         # you have the source: the steps can be followed


async def test_left_alone(chat):
    chat.send("README.md", BUILD)               # the README is what was asked for
    assert rc.check(chat.id, "job1") is None
    chat.send("pacman.exe", b"MZ1")
    assert chat.problems()
    chat.send("source.7z", b"7z\xbc\xaf'\x1c")  # may hold the source: no guessing
    assert rc.check(chat.id, "job1") is None
    assert rc.check(chat.id, None) is None


async def test_a_check_that_breaks_costs_nothing(chat, monkeypatch):
    monkeypatch.setattr(rc, "look", lambda *a: 1 / 0)
    assert rc.nudge(chat.id, "job1") is None
    rc.mark(chat.id, "job1")


# ---- with an agent


REPLIES: dict[str, int] = {}


def _writer(fixes: bool):
    """Sends a program with build instructions; told that they don't match, corrects them or not."""
    key = "fixes" if fixes else "stubborn"

    def run(messages, info):
        made = [r.content for r in _tool_returns(messages) if r.tool_name == "create_file"]
        told = any("doesn't match the files" in str(getattr(p, "content", "")) for m in messages for p in m.parts)
        again = any(isinstance(p, ToolCallPart) and "Double-click" in str(p.args) for m in messages for p in m.parts)
        if not made and not told:
            return ModelResponse(parts=[ToolCallPart("create_file", {"name": "pacman.exe", "content": "MZ"}),
                                        ToolCallPart("create_file", {"name": "README.md", "content": BUILD})])
        if told and fixes and not again:
            return ModelResponse(parts=[ToolCallPart("create_file", {"name": "README.md", "content": PLAY})])
        REPLIES[key] = REPLIES.get(key, 0) + 1
        return ModelResponse(parts=[TextPart("Here is the game.")])
    return run


SCRIPTS.update({"readme-fixes": _writer(True), "readme-stubborn": _writer(False)})


@pytest.mark.parametrize("script,marked", [("fixes", False), ("stubborn", True)])
async def test_it_goes_back_once(hq, script, marked):
    REPLIES.clear()
    await hq.start_worker()
    a = await hq.agent(name="Coder", model=f"fake:readme-{script}")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "Build me a game")
    (reply,) = await hq.wait_agent_replies(t["id"], 1, timeout=60)
    assert reply == "Here is the game." and REPLIES[script] == 2  # sent back once, never twice
    files = next(m for m in hq.messages(t["id"]) if m.role == Role.agent).meta["attachments"]
    assert sorted(f["name"] for f in files) == ["README.md", "pacman.exe"]
    readme = next(f for f in files if f["name"] == "README.md")
    assert bool(readme["readme"]) is marked
    assert b"cargo" in att.get(readme["id"]).data if marked else b"Double-click" in att.get(readme["id"]).data
    assert next(f for f in files if f["name"] == "pacman.exe")["readme"] is None


def _delegate(messages, info):
    """The same as a delegate, which hands in a WorkResult instead of a text."""
    out = _writer(True)(messages, info)
    if isinstance(out.parts[0], TextPart) and info.output_tools:
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"status": "done", "summary": "Built it."})])
    return out


SCRIPTS["readme-delegate"] = _delegate


async def test_a_delegates_readme_goes_back_too(hq):
    await hq.start_worker()
    coder = await hq.agent(name="Coder", description="Writes code", model="fake:readme-delegate")
    lead = await hq.agent(name="Lead", model="fake:boss", delegates=[coder["id"]])
    t = await hq.thread(lead["id"])
    await hq.say(t["id"], "Build me a game")
    (reply,) = await hq.wait_agent_replies(t["id"], 1, timeout=60)
    assert "Built it." in reply
    files = [att.get(f.id) for f in att.for_thread(t["id"])]  # the list comes without the bytes
    assert sorted(f.name for f in files) == ["README.md", "pacman.exe"]
    assert all(f.readme is None for f in files)
    assert b"Double-click" in next(f for f in files if f.name == "README.md").data
