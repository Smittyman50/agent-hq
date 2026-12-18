"""Tracing: one trace per conversation turn across workers, Phoenix session grouping,
OpenInference span kinds, and no screenshots in spans."""

from __future__ import annotations

import json

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic_ai import Agent

from app import telemetry

from .test_vision import _setup as vision_setup

EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def tracing():
    telemetry.setup_telemetry(exporter=EXPORTER, force=True)
    yield
    Agent.instrument_all(False)


@pytest.fixture(autouse=True)
def clear():
    EXPORTER.clear()


def spans():
    return EXPORTER.get_finished_spans()


async def settle(hq):
    """Let job spans close (they end just after the job is marked done), and keep only
    spans from this test's jobs."""
    import asyncio
    await asyncio.sleep(0.3)
    ids = {j.id for j in hq.jobs()}
    return [s for s in spans() if s.attributes.get("agent_hq.job_id") in ids]


def job_spans(kind, pool=None):
    return [s for s in (pool if pool is not None else spans()) if s.attributes.get("agent_hq.job_kind") == kind
            and s.name.startswith(f"{kind} ")]


def ancestors(span, by_id):
    out = []
    while span.parent is not None and span.parent.span_id in by_id:
        span = by_id[span.parent.span_id]
        out.append(span)
    return out


async def _team(hq, boss="fake:boss"):
    w = await hq.agent(name="Scout", description="research", model="fake:worker", pool="gpu")
    b = await hq.agent(name="Chief", model=boss, delegates=[w["id"]])
    return await hq.thread(b["id"])


async def test_turn_and_delegation_on_two_workers_are_one_trace(hq):
    await hq.start_worker(name="m1", pools=["default"])
    await hq.start_worker(name="m2", pools=["gpu"])
    t = await _team(hq)
    await hq.say(t["id"], "check feeds")
    await hq.wait_agent_replies(t["id"], 1)
    mine = await settle(hq)

    [turn], [task] = job_spans("turn", mine), job_spans("task", mine)
    assert turn.attributes["agent_hq.worker"] == "m1" and task.attributes["agent_hq.worker"] == "m2"
    assert task.context.trace_id == turn.context.trace_id
    by_id = {s.context.span_id: s for s in spans()}
    chain = ancestors(task, by_id)
    assert turn in chain  # the delegated job hangs under the turn that delegated it
    assert any(s.attributes.get("openinference.span.kind") == "TOOL" for s in chain)  # via the delegate call
    assert turn.attributes["output.value"] == "Report: Worker finished"


async def test_every_span_in_a_job_belongs_to_the_session(hq):
    await hq.start_worker(name="m1", pools=["default", "gpu"])
    t = await _team(hq)
    await hq.say(t["id"], "go")
    await hq.wait_agent_replies(t["id"], 1)
    inside = await settle(hq)
    assert inside and all(s.attributes["session.id"] == t["id"] for s in inside)
    kinds = {s.attributes.get("openinference.span.kind") for s in inside}
    assert {"LLM", "TOOL", "AGENT", "CHAIN"} <= kinds  # Phoenix's native span kinds
    meta = json.loads(job_spans("task", inside)[0].attributes["metadata"])
    assert meta["agent"] == "Scout" and meta["pool"] == "gpu"


async def test_background_report_joins_the_same_trace(hq):
    await hq.start_worker(name="m1", pools=["default", "gpu"])
    t = await _team(hq, boss="fake:boss-bg")
    await hq.say(t["id"], "long job")
    await hq.wait_agent_replies(t["id"], 2)
    mine = await settle(hq)
    turns, [task] = job_spans("turn", mine), job_spans("task", mine)
    assert len(turns) == 2
    assert {s.context.trace_id for s in [*turns, task]} == {turns[0].context.trace_id}


async def test_screenshots_never_enter_spans(hq, tmp_path, monkeypatch):
    await hq.start_worker()
    _, t, _ = await vision_setup(hq, tmp_path, monkeypatch)
    await hq.say(t["id"], "sign in please")
    await hq.wait_agent_replies(t["id"], 1)
    await settle(hq)
    vision_llm = [s for s in spans() if s.attributes.get("openinference.span.kind") == "LLM"
                  and "vision" in json.dumps(dict(s.attributes), default=str)]
    assert vision_llm  # the vision model's calls are traced...
    for s in spans():
        blob = json.dumps(dict(s.attributes), default=str)
        assert "iVBORw0KGgo" not in blob  # ...but no base64 PNG data anywhere


async def test_spans_land_in_their_own_phoenix_project(hq):
    """Phoenix files traces by the openinference.project.name resource attribute; without it
    everything goes to "default"."""
    await hq.start_worker(name="m1", pools=["default"])
    await hq.start_worker(name="m2", pools=["gpu"])
    t = await _team(hq)
    await hq.say(t["id"], "check feeds")
    await hq.wait_agent_replies(t["id"], 1)
    await settle(hq)
    assert spans()
    assert {s.resource.attributes.get("openinference.project.name") for s in spans()} == {"agent-hq"}


def _mcp_provider(keep: bool):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    out = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(telemetry._mcp_filter(SimpleSpanProcessor(out), keep))
    for scope, name in (("mcp-python-sdk", "MCP send tools/call screenshot"),
                        ("fastmcp", "server/discover"), ("pydantic-ai", "execute_tool screenshot")):
        with provider.get_tracer(scope).start_as_current_span(name):
            pass
    return {s.name: s for s in out.get_finished_spans()}


def test_mcp_protocol_spans_are_left_out():
    """The MCP libraries' own spans would show as 'unknown' in Phoenix and repeat the
    execute_tool span; only the tool call itself is exported."""
    assert list(_mcp_provider(keep=False)) == ["execute_tool screenshot"]


def test_mcp_protocol_spans_kept_and_labelled_on_request():
    got = _mcp_provider(keep=True)
    assert got["MCP send tools/call screenshot"].attributes["openinference.span.kind"] == "TOOL"
    assert got["server/discover"].attributes["openinference.span.kind"] == "CHAIN"
    assert "openinference.span.kind" not in (got["execute_tool screenshot"].attributes or {})


async def test_real_mcp_tool_call_exports_only_the_tool_span(hq):
    import sys
    from pathlib import Path

    from opentelemetry import trace as ot
    from opentelemetry.sdk.trace import SpanProcessor

    # Record what the MCP libraries emit on the live provider, before any filtering.
    seen: list[str] = []

    class Spy(SpanProcessor):
        def on_end(self, span):
            seen.append(telemetry._scope(span))

    ot.get_tracer_provider().add_span_processor(Spy())
    await hq.start_worker()
    srv = (await hq.http.post("/api/tool-servers", json={
        "name": "demo", "transport": "stdio", "command": sys.executable,
        "args": [str(Path(__file__).parent / "demo_mcp_server.py")], "approval_rules": {}})).json()
    await hq.agent(name="Calc", description="Adds", model="fake:worker", tool_server_ids=[srv["id"]])
    b = await hq.agent(name="Boss", model="fake:boss", delegates=["*"])
    t = await hq.thread(b["id"])
    await hq.say(t["id"], "add numbers")
    await hq.wait_agent_replies(t["id"], 1)
    await settle(hq)
    assert telemetry.MCP_SCOPES & set(seen), "the MCP libraries emitted no spans of their own"
    exported = spans()
    assert not [s for s in exported if telemetry._scope(s) in telemetry.MCP_SCOPES]
    names = [s.name for s in exported]
    assert any("tool" in n and "add" in n for n in names), names


async def test_a_scripts_tool_calls_are_child_spans_of_run_with_tools(hq, tmp_path):
    from .test_scripts_with_tools import CODE, setup

    CODE.update(timeout="120", code="for v in tools.{list_vms}():\n    print(tools.{restart_vm}(name=v))\n")
    (tmp_path / "bench").mkdir()
    (tmp_path / "lab").mkdir()
    await hq.start_worker()
    a, t = await setup(hq, (tmp_path / "bench", tmp_path / "lab"))
    await hq.say(t["id"], "restart them")
    await hq.wait_agent_replies(t["id"], 1, timeout=60)
    pool = await settle(hq)
    by_id = {s.context.span_id: s for s in spans()}
    children = [s for s in spans() if s.name.startswith("script_tool ")]
    assert sorted(s.name for s in children) == ["script_tool lab_list_vms", "script_tool lab_restart_vm",
                                                "script_tool lab_restart_vm"]
    for s in children:
        parent = by_id[s.parent.span_id]
        assert "run_with_tools" in parent.name, parent.name  # the execute_tool span
        assert s.attributes["openinference.span.kind"] == "TOOL" and s.attributes["tool.name"] in s.name
    assert any(s in pool for s in children)  # same job, same trace
    restart = next(s for s in children if s.attributes["tool.name"] == "lab_restart_vm")
    assert "restarted" in restart.attributes["output.value"]


async def test_huddle_turns_are_traced_per_agent_in_one_session(hq):
    await hq.start_worker(name="m1", pools=["default", "gpu"])
    # Plain replies: an echo would repeat the huddle catch-up, mentions included.
    from .conftest import SCRIPTS
    from pydantic_ai import ModelResponse, TextPart
    SCRIPTS["plain"] = lambda messages, info: ModelResponse(parts=[TextPart("Noted.")])
    duke = await hq.agent(name="Duke", model="fake:plain")
    scarlett = await hq.agent(name="Scarlett", model="fake:plain", pool="gpu")
    t = await hq.thread(duke["id"])
    await hq.say(t["id"], "hello")
    await hq.say(t["id"], "@Scarlett your view?")
    await hq.wait_agent_replies(t["id"], 2)
    turns = job_spans("turn", await settle(hq))
    assert sorted(s.name for s in turns) == ["turn Duke", "turn Scarlett"]
    assert {s.attributes["session.id"] for s in turns} == {t["id"]}
    by_name = {s.name: s.attributes for s in turns}
    assert by_name["turn Scarlett"]["agent_hq.agent_id"] == scarlett["id"]
    assert by_name["turn Scarlett"]["agent_hq.pool"] == "gpu"


async def test_each_next_action_is_a_trace_of_its_own(hq, monkeypatch):
    """A planned request's steps show in Phoenix as each one finishes, like goal turns:
    each is a root span linked to the turn, in the conversation's session."""
    from app import nextactions
    from app.config import reload_settings

    from . import test_next_actions  # registers the fake planner  # noqa: F401

    monkeypatch.setenv("AHQ_NEXT_ACTIONS", "1")
    reload_settings()
    await hq.start_worker()
    a = await hq.agent(name="Hi-Tech", model="fake:planner")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "build me a zork inspired text based game")
    await hq.wait_agent_replies(t["id"], 1)
    pool = await settle(hq)
    turn = job_spans("turn", pool)[0]
    steps = sorted((s for s in pool if s.name.startswith("next action ")), key=lambda s: s.attributes["agent_hq.step"])
    assert [s.name for s in steps] == ["next action 1/3 Hi-Tech: Write the room map",
                                       "next action 2/3 Hi-Tech: Write the parser",
                                       "next action 3/3 Hi-Tech: Test the game"]
    for s in steps:
        assert s.parent is None and s.context.trace_id != turn.context.trace_id  # its own trace
        assert [l.context.span_id for l in s.links] == [turn.context.span_id]
        assert s.attributes["session.id"] == t["id"]
        assert s.attributes["agent_hq.job_id"] == turn.attributes["agent_hq.job_id"]
        assert s.attributes["openinference.span.kind"] == "CHAIN"
        assert s.attributes["output.value"].startswith("[done] Did step")
        assert s.status.is_ok
    # The step's model calls and tool calls are inside its trace, not the turn's.
    by_id = {s.context.span_id: s for s in pool}
    inside = [s for s in pool if steps[0] in ancestors(s, by_id)]
    assert inside and all(s.context.trace_id == steps[0].context.trace_id for s in inside)
    assert all(s.attributes.get("agent_hq.step") == 1 for s in inside)
    plan = await nextactions.load(hq.runtime.broker.r, turn.attributes["agent_hq.job_id"])
    assert plan["steps"][0]["trace_id"] == format(steps[0].context.trace_id, "032x")
    monkeypatch.setenv("AHQ_NEXT_ACTIONS", "0")
    reload_settings()


async def test_a_message_sent_mid_request_is_an_event_in_the_turns_trace(hq):
    from . import test_steering as ts

    ts.SEEN.clear()
    ts.GATE.clear()
    _, t, g = await ts.start(hq, "steer-one-run", "before tool", text="what skills do we have?")
    await hq.say(t, "only the network ones")
    g.set()
    await hq.wait_agent_replies(t, 1)
    ts.GATE.clear()
    pool = await settle(hq)
    turn = job_spans("turn", pool)[0]
    said, = [s for s in pool if s.name == "message from you picked up by Hi-Tech"]
    assert said.context.trace_id == turn.context.trace_id
    assert said.attributes["input.value"] == "only the network ones"
    assert said.attributes["output.value"] == "Picked up with the next model request"
    assert said.attributes["session.id"] == t


def test_a_goal_team_members_task_is_a_trace_of_its_own():
    """Scarlett working an action Duke handed out: her own trace (Phoenix lists it), linked
    to Duke's turn; a plain delegation still continues the trace that queued it."""
    from types import SimpleNamespace

    from opentelemetry import trace

    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("turn Duke") as lead:
        queued_by = telemetry.current_traceparent()

    def job(meta):
        return SimpleNamespace(origin_thread_id="t1", assignee_agent_id="a1", id="j1", kind="task",
                               pool="default", attempts=1, depth=1, task="research", meta=meta,
                               trace_parent=queued_by)

    with telemetry.job_span(job({"goal_action": "act1", "goal_id": "g1"}), "Scarlett", "w1") as span:
        pass
    assert span.parent is None and span.context.trace_id != lead.context.trace_id
    assert [l.context.span_id for l in span.links] == [lead.context.span_id]
    assert span.attributes["session.id"] == "t1" and span.attributes["agent_hq.agent"] == "Scarlett"
    with telemetry.job_span(job({}), "Scout", "w1") as span:
        pass
    assert span.parent.span_id == lead.context.span_id and not span.links


def test_any_task_from_a_goal_is_its_own_trace_tagged_with_the_goal():
    """Work delegated from a goal's conversation is the goal's: its own trace, linked to
    the turn that handed it out, with agent_hq.goal_id on it (not a next-action trace)."""
    from types import SimpleNamespace

    from opentelemetry import trace

    tracer = trace.get_tracer("test")
    with tracer.start_as_current_span("turn Duke") as lead:
        queued_by = telemetry.current_traceparent()
    job = SimpleNamespace(origin_thread_id="t1", assignee_agent_id="a1", id="j2", kind="task",
                          pool="default", attempts=1, depth=1, task="verify",
                          meta={"goal_id": "g1"}, trace_parent=queued_by)
    with telemetry.job_span(job, "Scarlett", "w1") as span:
        pass
    assert span.attributes["agent_hq.goal_id"] == "g1"
    assert span.parent is None and [l.context.span_id for l in span.links] == [lead.context.span_id]
