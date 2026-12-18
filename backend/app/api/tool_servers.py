"""Registry of MCP tool servers. Register one here, then tick it on any agent."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlmodel import Session, select

from .. import approvals, resources
from ..webhooks import seal
from ..db import get_session
from ..models import AgentDef, Resource, ToolServer, Transport
from ..runtime import mcp_toolset

router = APIRouter(prefix="/api/tool-servers", tags=["tools"])


class ToolServerIn(BaseModel):
    name: str
    description: str = ""
    transport: Transport = Transport.http
    url: str | None = None
    command: str | None = None
    args: list[str] = []
    env: dict[str, str] = {}
    # HTTP headers (values come back encrypted when AHQ_SECRET_KEY is set; send them back as is)
    headers: dict[str, str] = {}
    catalog_name: str | None = None
    catalog_version: str | None = None
    prefix_tools: bool = True
    desktop: bool = False
    # {tool name or "*": "allow" | "ask" | "block"}; "*" can also be "ask_changes". None (left
    # out) keeps the current rules; a new server then starts with approvals.starting_rules.
    approval_rules: dict[str, str] | None = None
    eval_live: dict[str, bool] | None = None  # tools safe to run for real in tests
    shown_tools: list[str] | None = None  # None (left out) keeps the current list; [] = all
    read_only: bool = False
    # Every agent gets it without ticking it (not for desktops).
    all_agents: bool = False
    enabled: bool = True


def _check_shape(body: ToolServerIn, t: ToolServer | None = None) -> None:
    if body.all_agents and (body.desktop or (t is not None and t.resource_id)):
        raise HTTPException(422, "a desktop or workbench can't be given to all agents; "
                                 "make it a shared resource on the Resources page instead")


def _check_rules(rules: dict[str, str] | None) -> None:
    for tool, mode in (rules or {}).items():
        if mode not in approvals.MODES and not (tool == "*" and mode == approvals.ASK_CHANGES):
            raise HTTPException(422, f"approval for {tool} must be one of {', '.join(approvals.MODES)}")


@router.get("")
def list_servers(s: Session = Depends(get_session)) -> list[dict]:
    """Every tool server. `workbench`: it is one, so an agent with it gets the workbench settings."""
    kinds = resources.kinds(s)
    return [{**t.model_dump(mode="json"), "workbench": resources.is_workbench(t, kinds)}
            for t in s.exec(select(ToolServer).order_by(ToolServer.name)).all()]


@router.get("/tokens")
def token_state() -> dict:
    """Per server: whether Agent HQ looks after its bearer token (app/tool_tokens.py)."""
    from .. import tool_tokens

    return tool_tokens.get_state()


@router.post("/tokens/check")
async def check_tokens() -> dict:
    """Look at every tool server's token now, instead of waiting for the next check."""
    from .. import tool_tokens

    await tool_tokens.ensure()
    return tool_tokens.get_state()


def _headers(h: dict[str, str]) -> dict[str, str]:
    return {k.strip(): seal(v) for k, v in (h or {}).items() if k.strip()}


def _shown(names: list[str] | None) -> list[str]:
    return sorted({x.strip() for x in names or [] if x.strip()})


@router.post("", response_model=ToolServer, status_code=201)
def create_server(body: ToolServerIn, s: Session = Depends(get_session)):
    if s.exec(select(ToolServer).where(ToolServer.name == body.name)).first():
        raise HTTPException(409, f"a tool server named '{body.name}' already exists")
    _check_shape(body)
    _check_rules(body.approval_rules)
    rules = approvals.starting_rules(body.desktop) if body.approval_rules is None else body.approval_rules
    t = ToolServer(**{**body.model_dump(), "approval_rules": rules,
                      "eval_live": body.eval_live or {}, "shown_tools": _shown(body.shown_tools),
                      "headers": _headers(body.headers)})
    s.add(t)
    s.commit()
    s.refresh(t)
    _wake_tokens()
    return t


def _wake_tokens() -> None:
    from .. import tool_tokens

    tool_tokens.wake()


@router.put("/{server_id}", response_model=ToolServer)
def update_server(server_id: str, body: ToolServerIn, s: Session = Depends(get_session)):
    t = s.get(ToolServer, server_id)
    if not t:
        raise HTTPException(404)
    _check_shape(body, t)
    _check_rules(body.approval_rules)
    for k, v in body.model_dump(exclude={"approval_rules", "eval_live", "shown_tools", "headers"}).items():
        setattr(t, k, v)
    t.headers = _headers(body.headers)
    if body.approval_rules is not None:
        t.approval_rules = {k: v for k, v in body.approval_rules.items() if v}
    if body.eval_live is not None:
        t.eval_live = {k: bool(v) for k, v in body.eval_live.items()}
    if body.shown_tools is not None:
        t.shown_tools = _shown(body.shown_tools)
    s.add(t)
    if t.resource_id and (res := s.get(Resource, t.resource_id)):
        s.flush()
        resources.sync_token(s, res)  # a desktop's or workbench's token header stays as it is
    s.commit()
    s.refresh(t)
    _wake_tokens()
    return t


@router.delete("/{server_id}", status_code=204)
def delete_server(server_id: str, s: Session = Depends(get_session)):
    t = s.get(ToolServer, server_id)
    if not t:
        raise HTTPException(404)
    if t.resource_id:
        raise HTTPException(409, f"{t.name} belongs to a resource; delete or detach it on the "
                                 "Resources page instead")
    for a in s.exec(select(AgentDef)).all():
        if server_id in a.tool_server_ids:
            a.tool_server_ids = [i for i in a.tool_server_ids if i != server_id]
            s.add(a)
    s.delete(t)
    s.commit()


@router.get("/{server_id}/tools")
async def probe_server(server_id: str, s: Session = Depends(get_session)):
    """Connect to the server and list its tools (the UI's 'Test' button)."""
    t = s.get(ToolServer, server_id)
    if not t:
        raise HTTPException(404)
    try:
        ts = mcp_toolset(t)
        async with ts:
            tools = await ts.client.list_tools()
        out = []
        for x in tools:
            hint = approvals.suggested(getattr(x, "meta", None))
            ann = getattr(x, "annotations", None)
            read_only = bool(ann and getattr(ann, "readOnlyHint", None)) or t.read_only
            out.append({"name": x.name, "description": x.description, "suggested_approval": hint,
                        "approval": approvals.mode_for(t.approval_rules, x.name, getattr(x, "meta", None), read_only),
                        "read_only_hint": read_only,
                        "safe_in_tests": (t.eval_live or {}).get(x.name, read_only),
                        "shown": not t.shown_tools or x.name in t.shown_tools})
        return out
    except Exception as e:
        raise HTTPException(502, f"could not reach {t.name}: {e}") from e
