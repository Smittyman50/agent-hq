"""Two of an agent's tool servers serving a tool of the same name (Prefix tool names off, e.g.
every lab tools instance's `capabilities`): the later one's is renamed, not a failed run."""

from __future__ import annotations

from pydantic_ai import Agent
from pydantic_ai.models.test import TestModel
from pydantic_ai.toolsets import FunctionToolset

from app.models import ToolServer
from app.runtime import DistinctNamesToolset, original_tool_name


def _server(label: str) -> FunctionToolset:
    ts = FunctionToolset()

    @ts.tool_plain
    def capabilities() -> str:
        """What this server can do."""
        return f"{label} capabilities"

    @ts.tool_plain
    def only_here() -> str:
        """A tool no other server has."""
        return f"{label} only"

    return ts


def _network() -> FunctionToolset:
    ts = FunctionToolset()

    @ts.tool_plain
    def capabilities() -> str:
        """What this server can do."""
        return "network capabilities"

    return ts


async def test_clashing_names_are_renamed_and_still_reach_their_server():
    first = _network()
    second = DistinctNamesToolset(_server("monitoring"), server_name="lab-monitoring", earlier=[first])
    model = TestModel()
    result = await Agent(model, toolsets=[first, second]).run("check")
    names = {t.name: t for t in model.last_model_request_parameters.function_tools}
    assert set(names) == {"capabilities", "lab_monitoring_capabilities", "only_here"}
    assert names["lab_monitoring_capabilities"].description.startswith("(From lab-monitoring.)")
    returns = {p.tool_name: p.content for m in result.all_messages() for p in m.parts
               if getattr(p, "part_kind", "") == "tool-return"}
    assert returns["capabilities"] == "network capabilities"
    assert returns["lab_monitoring_capabilities"] == "monitoring capabilities"
    assert second.renamed == {"lab_monitoring_capabilities": "capabilities"}


async def test_no_clash_no_rename():
    first = _network()
    second = DistinctNamesToolset(_server("x"), server_name="lab-x", earlier=[])
    model = TestModel()
    await Agent(model, toolsets=[second]).run("check")
    assert {t.name for t in model.last_model_request_parameters.function_tools} == {"capabilities", "only_here"}
    assert first is not None


def test_original_names_for_approval_rules():
    plain = ToolServer(name="lab-monitoring", prefix_tools=False)
    assert original_tool_name(plain, "lab_monitoring_capabilities", {"lab_monitoring_capabilities": "capabilities"}) == "capabilities"
    assert original_tool_name(plain, "gitea_runs", {}) == "gitea_runs"  # a server's own tool keeps its name
    prefixed = ToolServer(name="web", prefix_tools=True)
    assert original_tool_name(prefixed, "web_fetch") == "fetch"
