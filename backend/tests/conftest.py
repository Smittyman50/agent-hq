"""Test harness.

* A real redis-server (Valkey-compatible) is started for the session.
* Workers run in-process, against the same Redis, with scripted fake models.
* Postgres tests start a throwaway cluster when the binaries are available.

The fake "boss" model reads the team roster out of its instructions (exactly as a
real model would) and delegates to whoever is listed first, so these tests also
prove nothing about agent names is hard-coded.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import subprocess
import time
from pathlib import Path

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver
from pydantic_ai import ModelMessage, ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from sqlmodel import select

from app import db
from app.broker import Broker
from app.config import reload_settings, settings
from app.llm import register_model_factory
from app.main import create_app
from app.models import Job, JobStatus, Message, Role
from app.runtime import Runtime
from app.worker import Worker

# --------------------------------------------------------------------------- fake models


def _naming_the_chat(messages: list[ModelMessage]) -> bool:
    from app.titles import RULES

    return _instructions(messages).startswith(RULES[:40])


def _planning(messages: list[ModelMessage]) -> bool:
    """A next-actions planning or revise request (app/nextactions.py)."""
    text = _instructions(messages)
    return text.startswith("You plan next actions for") or text.startswith("You keep the plan of next actions")


def _titled(name: str):
    """SCRIPTS[name], except that the chat-naming request after a first reply gets a fixed
    title, so it can't overwrite what a test recorded about the turn itself. A script that
    sets names_chats = True answers it itself (test_titles does)."""
    import inspect

    script = SCRIPTS[name]
    if getattr(script, "names_chats", False):
        return script
    if inspect.iscoroutinefunction(script):
        async def afn(messages, info):
            if _naming_the_chat(messages):
                return ModelResponse(parts=[TextPart("Test chat")])
            if _planning(messages) and not getattr(script, "plans", False):
                return ModelResponse(parts=[TextPart("DIRECT")])
            return await script(messages, info)
        return afn

    def fn(messages, info):
        if _naming_the_chat(messages):
            return ModelResponse(parts=[TextPart("Test chat")])
        if _planning(messages) and not getattr(script, "plans", False):
            return ModelResponse(parts=[TextPart("DIRECT")])
        return script(messages, info)
    return fn


def _instructions(messages: list[ModelMessage]) -> str:
    for m in reversed(messages):
        if getattr(m, "instructions", None):
            return m.instructions
    return ""


def _last_prompt(messages: list[ModelMessage]) -> str:
    """The latest message to the model, without what Agent HQ puts in front of it."""
    from app.context import without_turn_context

    for m in reversed(messages):
        for p in getattr(m, "parts", []):
            if p.part_kind == "user-prompt":
                c = without_turn_context(p.content)
                return c if isinstance(c, str) else str(c)
    return ""


def _turn_context(messages: list[ModelMessage]) -> str:
    """What Agent HQ put in front of the latest prompt that has it (context.turn_context):
    recalled memories and documents, skills that may fit, the time."""
    from app.context import without_turn_context

    for m in reversed(messages):
        for p in getattr(m, "parts", []):
            if p.part_kind == "user-prompt":
                c = p.content if isinstance(p.content, str) else next(
                    (x for x in p.content if isinstance(x, str)), "")
                if (rest := without_turn_context(c)) != c:
                    return c[:len(c) - len(rest)]
    return ""


def _tool_returns(messages: list[ModelMessage]) -> list[ToolReturnPart]:
    """Tool returns since the latest user prompt."""
    out: list[ToolReturnPart] = []
    for m in reversed(messages):
        parts = getattr(m, "parts", [])
        if any(p.part_kind == "user-prompt" for p in parts):
            break
        out.extend(p for p in parts if isinstance(p, ToolReturnPart))
    return out


def boss(background: bool):
    def fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = _last_prompt(messages)
        if prompt.startswith("[Background job"):
            result = json.loads(prompt.split("Result: ", 1)[1].split("\n", 1)[0])
            return ModelResponse(parts=[TextPart(f"Update for you: {result['summary']}")])
        returns = _tool_returns(messages)
        if returns:
            r = returns[-1].content
            return ModelResponse(parts=[TextPart(f"Report: {r['summary']}")])
        roster = _instructions(messages).partition("Team members you can delegate to:")[2]
        team = re.findall(r"^- ([^:]+):", roster, re.M)
        if not team:
            n = sum(1 for m in messages if getattr(m, "kind", "") == "request")
            return ModelResponse(parts=[TextPart(f"I have no team. (turn {n}: {prompt[:60]})")])
        return ModelResponse(parts=[ToolCallPart("delegate", {
            "agent_name": team[0], "task": f"Please handle: {prompt}", "background": background})])
    return fn


def worker_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
    returns = _tool_returns(messages)
    tools = {t.name for t in info.function_tools}
    if "demo_add" in tools and not returns:
        return ModelResponse(parts=[ToolCallPart("demo_add", {"a": 2, "b": 3})])
    extra = f" (tool said {returns[-1].content})" if returns else ""
    if not info.output_tools:  # a top-level agent: it answers in text, there's no WorkResult tool
        return ModelResponse(parts=[TextPart(f"Worker finished{extra}")])
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
        "status": "done", "summary": f"Worker finished{extra}", "details": _last_prompt(messages)})])


def broken(messages, info):
    raise RuntimeError("model server unreachable")


HANG = {"calls": 0}


async def hang_once(messages, info):
    """First call hangs (the worker 'dies' mid-job); later calls succeed."""
    HANG["calls"] += 1
    if HANG["calls"] == 1:
        await asyncio.sleep(3600)
    return worker_fn(messages, info)


async def slow_worker(messages, info):
    """Takes longer than redis-py's default 5 s socket timeout (a real browsing task)."""
    if not _tool_returns(messages):
        await asyncio.sleep(7)
    return worker_fn(messages, info)


def alert(messages, info):
    return ModelResponse(parts=[TextPart("Handled event: " + _last_prompt(messages).split("\n\n")[1])])


def spawner(spawns: int = 1, role: str = "Feed reader"):
    """Uses spawn_subagent `spawns` times (if it has the tool), then reports every result."""
    def fn(messages, info):
        tools = {t.name for t in info.function_tools}
        prompt = _last_prompt(messages)
        returns = [r for r in reversed(_tool_returns(messages)) if r.tool_name == "spawn_subagent"]
        if "spawn_subagent" not in tools:
            return ModelResponse(parts=[TextPart("I can't create sub-agents.")])
        if "made no tool call" in prompt:  # Agent HQ sent "I'll do it myself" back: do it
            return ModelResponse(parts=[TextPart("Done without sub-agents: I read the feeds myself.")])
        if prompt.startswith("[Sub-agent request") and "denied" in prompt:
            return ModelResponse(parts=[TextPart("Understood, I'll do it myself.")])
        if len(returns) < spawns:
            return ModelResponse(parts=[ToolCallPart("spawn_subagent", {
                "role": role, "task": f"Read part {len(returns) + 1} of: {prompt[:80]}",
                "why_not_existing_agents": "Nobody on the team reads feeds in parallel."})])
        return ModelResponse(parts=[TextPart(" | ".join(
            f"{r.content.get('status')}: {r.content.get('summary')}" for r in returns))])
    return fn


def requester(messages, info):
    """Asks for sub-agents; once approved, spawns one; reports what happened."""
    prompt = _last_prompt(messages)
    returns = _tool_returns(messages)
    if prompt.startswith("[Sub-agent request") or "made no tool call" in prompt:
        return spawner(1)(messages, info)
    if not returns:
        return ModelResponse(parts=[ToolCallPart("request_subagents", {
            "why": "Twelve feeds to read before the morning brief; in parallel it's faster.",
            "why_not_existing_agents": "No existing agent reads feeds; this is a one-off.",
            "subagents": [{"role": "Feed reader", "purpose": "Read six feeds and list headlines",
                           "est_minutes": 5}], "hours": 2})])
    return ModelResponse(parts=[TextPart(f"Request: {returns[-1].content['status']}")])


RETRY = {"calls": 0}


def retrying(messages, info):
    """Calls a tool that doesn't exist first (costs a second model request)."""
    if not _tool_returns(messages) and not any(
            p.part_kind == "retry-prompt" for m in messages for p in getattr(m, "parts", [])):
        return ModelResponse(parts=[ToolCallPart("no_such_tool", {})])
    return worker_fn(messages, info)


def coder(calls: int = 1):
    """Runs print(6*7) on its workbench `calls` times, then reports what came back."""
    def fn(messages, info):
        tool = next((t.name for t in info.function_tools if t.name.endswith("run_python")), None)
        returns = [r for r in reversed(_tool_returns(messages)) if r.tool_name == tool]
        if tool is None:
            return ModelResponse(parts=[TextPart("I have no workbench.")])
        if len(returns) < calls:
            return ModelResponse(parts=[ToolCallPart(tool, {"code": "print(6*7)"})])
        def show(c):
            return c.get("stdout", "").strip() if isinstance(c, dict) else str(c)
        return ModelResponse(parts=[TextPart(" | ".join(show(r.content) for r in returns))])
    return fn


def skilled(messages, info):
    """Loads the first skill listed with its prompt and reports its first step;
    without one listed, says which skill tools it has."""
    import re as _re
    returns = [r for r in reversed(_tool_returns(messages)) if r.tool_name == "load_skill"]
    listed = _re.findall(r"^- ([a-z0-9_]+): ", _turn_context(messages), _re.M)
    if returns:
        c = returns[-1].content
        return ModelResponse(parts=[TextPart(f"Following {c.get('name')} v{c.get('version')}: "
                                             f"{c.get('procedure', c.get('error', ''))[:60]}")])
    if listed and "load_skill" in {t.name for t in info.function_tools}:
        return ModelResponse(parts=[ToolCallPart("load_skill", {"name": listed[0]})])
    tools = sorted(t.name for t in info.function_tools if "skill" in t.name)
    return ModelResponse(parts=[TextPart("skill tools: " + ", ".join(tools))])


def proposer(revise: str | None = None):
    """Proposes a skill (or a revision), then reports the result."""
    def fn(messages, info):
        returns = [r for r in reversed(_tool_returns(messages)) if r.tool_name == "propose_skill"]
        if "propose_skill" not in {t.name for t in info.function_tools}:
            return ModelResponse(parts=[TextPart("I can't propose skills.")])
        if not returns:
            args = {"name": "check_pve_backups", "title": "Check Proxmox backups",
                    "when_to_use": "When asked whether last night's Proxmox backups worked.",
                    "steps": "1. Open PBS on rewind.\n2. Check the TrueNAS datastore's last job.\n3. Report failures first.",
                    "reason": "I worked this out today and it will come up again."}
            if revise:
                args.update(revise=revise, steps="1. Open PBS on rewind.\n2. Check the last job AND verify job.\n3. Report failures first.",
                            reason="Verify jobs fail separately; the old steps missed them.")
            return ModelResponse(parts=[ToolCallPart("propose_skill", args)])
        c = returns[-1].content
        return ModelResponse(parts=[TextPart(f"{c['status']}: {c['summary']}")])
    return fn


def busy(calls: int = 3):
    """Calls list_skills `calls` times (tool calls that cost nothing), then replies."""
    def fn(messages, info):
        n = len([r for r in _tool_returns(messages) if r.tool_name == "list_skills"])
        if n < calls and "list_skills" in {t.name for t in info.function_tools}:
            return ModelResponse(parts=[ToolCallPart("list_skills", {"query": f"pass {n + 1}"})])
        return ModelResponse(parts=[TextPart(f"Done after {n} looks: {_last_prompt(messages)[:40]}")])
    return fn


REFLECTED: list[str] = []


def reflector(messages, info):
    """Looks back: a lesson from your 👎 note or correction, a skill after multi-step work."""
    prompt = _last_prompt(messages)
    REFLECTED.append(prompt)
    why = prompt.split("\n", 1)[0]
    lessons, ideas = [], []
    m = re.search(r"you rated it 👎: “([^”]+)”", why)
    if m:
        lessons.append({"text": f"Mike wants: {m.group(1)}", "kind": "preference"})
    c = re.search(r"you corrected it: “([^”]+)”", why)
    if c:
        lessons.append({"text": f"Correction from Mike: {c.group(1)}", "kind": "preference"})
    rule = re.search(r"you corrected it: “(from now on[^”]*)”", why, re.I)
    profile = [{"text": rule.group(1).split(",", 1)[-1].strip().capitalize() + ".",
                "reason": "Stated as a standing rule."}] if rule else []
    if "tool calls" in why:
        ideas.append({"name": "survey_skills", "title": "Survey the team's skills",
                      "when_to_use": "When asked which skills the team has.",
                      "steps": "1. Call list_skills.\n2. Call it again with a narrower query.\n3. Summarise.",
                      "reason": "It took several calls to get right today."})
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {
        "summary": "I looked back at this.", "skills": ideas, "lessons": lessons, "profile": profile})])


def whoami(messages, info):
    """Replies with the profile block from its instructions (or 'no profile')."""
    text = next((m.instructions for m in reversed(messages) if getattr(m, "instructions", None)), "") or ""
    i = text.find("## About the user")
    return ModelResponse(parts=[TextPart(text[i:].split("\n## ", 1)[0] if i >= 0 else "no profile")])


def reader(messages, info):
    """Searches the knowledge library for the prompt, then reports what it found and
    whether excerpts came with its prompt."""
    tools = {t.name for t in info.function_tools}
    got = [r for r in _tool_returns(messages) if r.tool_name == "search_knowledge"]
    excerpts = "<recalled-knowledge>" in _turn_context(messages)
    if "search_knowledge" not in tools:
        return ModelResponse(parts=[TextPart(f"no library; excerpts={excerpts}")])
    if not got:
        return ModelResponse(parts=[ToolCallPart("search_knowledge", {"query": _last_prompt(messages)})])
    results = got[0].content["results"]
    top = results[0]["title"] + " / " + results[0]["section"] if results else "nothing"
    return ModelResponse(parts=[TextPart(f"found {top}; excerpts={excerpts}")])


def docreader(messages, info):
    """Turns each '## ' heading of a document into a skill."""
    prompt = _last_prompt(messages)
    heads = re.findall(r"^## (.+)$", prompt, re.M)
    ideas = [{"name": re.sub(r"\W+", "_", h.lower()).strip("_"), "title": h,
              "when_to_use": f"When you need to {h.lower()}.", "steps": f"Follow the {h} steps.",
              "reason": "From the runbook."} for h in heads[:2]]
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                                             {"summary": f"{len(ideas)} procedures.", "skills": ideas})])


def operator(messages, info):
    """Lists the VMs, restarts 'web', then reports what each tool said."""
    tools = {t.name for t in info.function_tools}
    lister = next((t for t in tools if t.endswith("list_vms")), None)
    restarter = next((t for t in tools if t.endswith("restart_vm")), None)
    done = {r.tool_name: r.content for r in _tool_returns(messages)}
    if lister and lister not in done:
        return ModelResponse(parts=[ToolCallPart(lister, {})])
    if restarter and restarter not in done:
        return ModelResponse(parts=[ToolCallPart(restarter, {"name": "web"})])
    return ModelResponse(parts=[TextPart(f"VMs: {done.get(lister)}. Restart: {done.get(restarter)}")])


def judge(messages, info):
    """Passes a reply unless it says something wasn't available in the test run."""
    prompt = _last_prompt(messages)
    reply = prompt.split("The agent's reply:", 1)[-1].split("The criterion:", 1)[0]
    ok = "not available" not in reply.lower()
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                                             {"passed": ok, "reason": "fine" if ok else "a tool was missing"})])


def summarizer(messages, info):
    """Summarises by counting the user turns it was given and quoting the first."""
    prompt = _last_prompt(messages)
    users = [l for l in prompt.splitlines() if l.startswith("User: ")]
    first = users[0][6:40] if users else ""
    return ModelResponse(parts=[TextPart(f"- {len(users)} earlier user turns; first asked: {first}")])


def historian(messages, info):
    """Reports how much history it was given and whether it starts with a summary."""
    first = next((p.content for m in messages for p in getattr(m, "parts", [])
                  if getattr(p, "part_kind", "") == "user-prompt"), "")
    return ModelResponse(parts=[TextPart(f"messages={len(messages)} summary={str(first).startswith('[Summary')}")])


def alerter(messages, info):
    """Sends an alert about the prompt if it has send_alert, then reports what came back."""
    returns = [r for r in _tool_returns(messages) if r.tool_name == "send_alert"]
    if "send_alert" not in {t.name for t in info.function_tools}:
        return ModelResponse(parts=[TextPart("I can't send alerts.")])
    if not returns:
        return ModelResponse(parts=[ToolCallPart("send_alert", {
            "message": f"WAN down: {_last_prompt(messages)[:60]}", "severity": "critical"})])
    return ModelResponse(parts=[TextPart(f"alert {returns[-1].content['status']}")])


def curator(messages, info):
    """The skill review: archives every stale skill, merges skills that share a title,
    and names one skill that doesn't exist (which is skipped)."""
    prompt = _last_prompt(messages)
    blocks = re.findall(r"^## ([a-z0-9_]+) .*?\nTitle: (.*?)\n(.*?)(?=^## |\Z)", prompt, re.M | re.S)
    out, by_title = [], {}
    for name, title, rest in blocks:
        if "STALE:" in rest:
            out.append({"action": "archive", "skills": [name], "reason": f"{name} is stale."})
        by_title.setdefault(title, []).append(name)
    for title, names in by_title.items():
        if len(names) > 1:
            out.append({"action": "merge", "skills": names, "reason": "They do the same job.",
                        "new": {"title": title, "when_to_use": "When checking the backups.",
                                "steps": "1. One merged procedure for " + ", ".join(names) + "."}})
    out.append({"action": "archive", "skills": ["no_such_skill"], "reason": "?"})
    return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name,
                                             {"summary": f"Looked at {len(blocks)} skills.", "suggestions": out})])


SCRIPTS = {"boss": boss(False), "curator": curator, "alerter": alerter, "boss-bg": boss(True), "worker": worker_fn, "broken": broken,
           "hang-once": hang_once, "alert": alert, "slow-worker": slow_worker,
           "spawner": spawner(1), "spawner-2": spawner(2), "spawn-alpha": spawner(1, "Alpha"),
           "requester": requester, "retrying": retrying,
           "coder": coder(1), "coder-2": coder(2),
           "skilled": skilled, "proposer": proposer(), "reviser": proposer("check_pve_backups"),
           "busy": busy(3), "reflector": reflector, "whoami": whoami,
           "reader": reader, "docreader": docreader, "operator": operator, "judge": judge,
           "summarizer": summarizer, "historian": historian,
           "echo": lambda m, i: ModelResponse(parts=[TextPart(f"You said: {_last_prompt(m)[:80]}")])}


@pytest.fixture(autouse=True)
def fake_models():
    HANG["calls"] = 0
    register_model_factory("fake", lambda name: FunctionModel(_titled(name), model_name=name))


# --------------------------------------------------------------------------- services


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="session")
def redis_url():
    exe = shutil.which("valkey-server") or shutil.which("redis-server")
    if not exe:
        pytest.skip("valkey-server/redis-server not installed")
    port = _free_port()
    proc = subprocess.Popen([exe, "--port", str(port), "--save", "", "--appendonly", "no"],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(0.5)
    yield f"redis://127.0.0.1:{port}/0"
    proc.terminate()
    proc.wait()


def _pg_bin() -> Path | None:
    """Postgres server binaries: AHQ_TEST_PG_BIN, or the newest /usr/lib/postgresql/N/bin."""
    if os.environ.get("AHQ_TEST_PG_BIN"):
        return Path(os.environ["AHQ_TEST_PG_BIN"])
    found = [p.parent for p in Path("/usr/lib/postgresql").glob("*/bin/initdb")]
    return max(found, key=lambda b: int(b.parent.name) if b.parent.name.isdigit() else 0) if found else None


PG_BIN = _pg_bin()

# AHQ_TEST_STRICT=1 (the deploy sets it): a test that skips because something it needs isn't
# installed fails instead, so a deploy can't pass with part of the suite quietly left out.
# Only skips listed here are expected even then.
STRICT = os.environ.get("AHQ_TEST_STRICT") == "1"
EXPECTED_SKIPS = (
    "these only exist on Postgres",  # the SQLite run of a Postgres-only check
    # Real Go and Rust builds (test_workbench.py) need the toolchains, which are in the
    # workbench image, not the test image. The deploy builds the workbench image after the
    # tests, and its Dockerfile runs go version and rustc --version, so a broken toolchain
    # still fails the deploy.
    "(it is in the workbench image)",
)


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    rep = outcome.get_result()
    if STRICT and rep.skipped and not any(s in str(rep.longrepr) for s in EXPECTED_SKIPS):
        rep.outcome = "failed"
        rep.longrepr = (f"skipped in strict mode (AHQ_TEST_STRICT=1), so part of the suite didn't run: "
                        f"{rep.longrepr}")


@pytest.fixture(scope="session")
def postgres_url():
    if PG_BIN is None or not (PG_BIN / "initdb").exists():
        pytest.skip("Postgres binaries not available")
    import tempfile
    root = Path(tempfile.mkdtemp(prefix="ahq-pg-"))
    root.chmod(0o777)  # the cluster runs as the postgres user when tests run as root
    data = root / "data"
    port = _free_port()
    as_pg = ["runuser", "-u", "postgres", "--"] if os.geteuid() == 0 else []
    subprocess.run([*as_pg, str(PG_BIN / "initdb"), "-D", str(data), "-A", "trust", "-U", "postgres", "-E", "UTF8", "--locale=C.UTF-8"],
                   check=True, capture_output=True)
    subprocess.run([*as_pg, str(PG_BIN / "pg_ctl"), "-D", str(data), "-o",
                    f"-p {port} -k /tmp -c listen_addresses=127.0.0.1", "-w", "-l", str(root / "pg.log"), "start"],
                   check=True, capture_output=True)
    subprocess.run([*as_pg, str(PG_BIN / "createdb"), "-h", "127.0.0.1", "-p", str(port),
                    "-U", "postgres", "agent_hq"], check=True, capture_output=True)
    yield f"postgresql://postgres@127.0.0.1:{port}/agent_hq"
    subprocess.run([*as_pg, str(PG_BIN / "pg_ctl"), "-D", str(data), "-m", "fast", "stop"],
                   capture_output=True)
    shutil.rmtree(root, ignore_errors=True)


_PG_TEMPLATE = "ahq_template"
_template_ready = False


@pytest.fixture
def pg_test_db(postgres_url, tmp_path, monkeypatch):
    """A fresh, migrated Postgres database for one test, copied from a template that is
    migrated once per session (CREATE DATABASE ... TEMPLATE is much faster than migrating
    every time). Dropped afterwards."""
    global _template_ready
    import uuid

    from sqlalchemy import create_engine, text

    base = postgres_url.rsplit("/", 1)[0]
    admin = create_engine(postgres_url.replace("postgresql://", "postgresql+psycopg://"),
                          isolation_level="AUTOCOMMIT")
    if not _template_ready:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{_PG_TEMPLATE}"'))
            c.execute(text(f'CREATE DATABASE "{_PG_TEMPLATE}"'))
        monkeypatch.setenv("AHQ_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("AHQ_DB_URL", f"{base}/{_PG_TEMPLATE}")
        reload_settings()
        db.reset_engine()
        db.init_db()
        db.engine().dispose()  # a template can't be copied while anyone is connected to it
        _template_ready = True
    name = f"t_{uuid.uuid4().hex[:12]}"
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}" TEMPLATE "{_PG_TEMPLATE}"'))
    yield f"{base}/{name}"
    db.engine().dispose()
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture
async def hq(request, tmp_path, monkeypatch, redis_url):
    """API app + runtime against fresh Redis and a fresh database: SQLite, or with
    AHQ_TEST_DB=postgres a Postgres database of its own (pg_test_db). Use hq.start_worker()
    to add workers."""
    db_url = os.environ.get("AHQ_TEST_DB_URL", "")
    if os.environ.get("AHQ_TEST_DB") == "postgres":
        db_url = request.getfixturevalue("pg_test_db")
    monkeypatch.setenv("AHQ_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AHQ_REDIS_URL", redis_url)
    monkeypatch.setenv("AHQ_DB_URL", db_url)
    # Next actions add a planning request to every big enough message; the scripted models
    # here answer one request each, so planning is on only in test_next_actions.py.
    monkeypatch.setenv("AHQ_NEXT_ACTIONS", os.environ.get("AHQ_TEST_NEXT_ACTIONS", "0"))
    # So does checking a reply against what was read: on only in test_reply_check.py.
    monkeypatch.setenv("AHQ_CHECK_REPLIES", "0")
    reload_settings()
    db.reset_engine()
    db.init_db()
    h = Harness(redis_url)
    await h.broker.r.flushdb()
    yield h
    await h.close()


class Harness:
    def __init__(self, redis_url: str) -> None:
        self.broker = Broker(redis_url)
        self.saver = InMemorySaver()  # shared by all in-process workers, like Postgres would be
        self.runtime = Runtime(self.broker)
        self.app = create_app(lifespan_=None)
        self.app.state.broker = self.broker
        self.app.state.runtime = self.runtime
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                      base_url="http://test")
        self.sign_in()
        self.anon = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                      base_url="http://test")
        self.workers: list[Worker] = []

    def sign_in(self) -> None:
        """Every API call needs a sign-in: the tests use an API token for an account
        "tester". Call again after switching to another database."""
        from app import auth
        from app.models import User

        with db.session() as s:
            user = s.exec(select(User).where(User.username == "tester")).first()
            if user is None:
                user = User(username="tester", password_hash=auth.hash_password("correct horse battery"))
                s.add(user)
                s.commit()
                s.refresh(user)
        self.user = user
        _, self.token = auth.create_token(user, "tests", None)
        self.http.headers["Authorization"] = f"Bearer {self.token}"

    async def start_worker(self, name="w1", pools=("default",), concurrency=4,
                           claim_idle_ms=60000, checkpointer=None) -> Worker:
        rt = Runtime(Broker(self.broker.url), checkpointer or self.saver)
        w = Worker(rt, name=name, pools=list(pools), concurrency=concurrency,
                   claim_idle_ms=claim_idle_ms, heartbeat=0.2)
        await w.start()
        self.workers.append(w)
        return w

    async def agent(self, **kw) -> dict:
        r = await self.http.post("/api/agents", json=kw)
        assert r.status_code == 201, r.text
        return r.json()

    async def thread(self, agent_id: str) -> dict:
        r = await self.http.post("/api/threads", json={"agent_id": agent_id})
        assert r.status_code == 201, r.text
        return r.json()

    async def say(self, thread_id: str, text: str) -> None:
        r = await self.http.post(f"/api/threads/{thread_id}/messages", json={"content": text})
        assert r.status_code == 202, r.text

    def messages(self, thread_id: str) -> list[Message]:
        with db.session() as s:
            return list(s.exec(select(Message).where(Message.thread_id == thread_id)
                               .order_by(Message.created_at)).all())

    def jobs(self) -> list[Job]:
        with db.session() as s:
            return list(s.exec(select(Job).order_by(Job.created_at)).all())

    async def wait_agent_replies(self, thread_id: str, n: int, timeout: float = 15) -> list[str]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            replies = [m.content for m in self.messages(thread_id) if m.role == Role.agent]
            if len(replies) >= n and all(j.status in (JobStatus.done, JobStatus.failed)
                                         for j in self.jobs()):
                return replies
            await asyncio.sleep(0.05)
        raise AssertionError(f"timed out; messages={[(m.role, m.content) for m in self.messages(thread_id)]}"
                             f" jobs={[(j.kind, j.status, j.attempts) for j in self.jobs()]}")

    async def close(self) -> None:
        for w in self.workers:
            await w.stop(graceful=False)
            await w.broker.close()
        await self.http.aclose()
        await self.anon.aclose()
        await self.broker.close()
