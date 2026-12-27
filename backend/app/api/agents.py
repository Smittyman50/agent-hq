"""CRUD for agent definitions, plus import/export as JSON."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlmodel import Session, select

from .. import approvals
from ..db import get_session
from ..models import (AgentDef, LearningMode, ModelProvider, Subscription, SubagentMode, ToolServer, _now,
                      default_subagent_limits)

router = APIRouter(prefix="/api/agents", tags=["agents"])


class AgentIn(BaseModel):
    name: str
    description: str = ""
    pronouns: str = ""
    instructions: str = ""
    provider_id: str | None = None
    model: str = ""
    vision_provider_id: str | None = None
    vision_model: str = ""
    vision_same_model: bool = False
    vision_coords: str = "relative_1000"
    vision_zoom: bool = True
    sees_images: bool = False
    fallback_provider_id: str | None = None
    fallback_model: str = ""
    # "" (model default) | off | on | minimal | low | medium | high | xhigh | max
    thinking: str | None = ""
    # Same values, for planning next actions; None = high.
    plan_thinking: str | None = None
    memory_enabled: bool = True
    pool: str = "default"
    tool_server_ids: list[str] = []
    delegates: list[str] = []
    desktop_url: str | None = None
    is_default: bool = False
    enabled: bool = True
    # Sub-agents: off | ask | allowed, and the limits that apply (see models.default_subagent_limits).
    subagent_mode: SubagentMode = SubagentMode.off
    subagent_limits: dict[str, Any] | None = None
    # Skills: off | propose (default) | auto
    learning_mode: LearningMode = LearningMode.propose
    use_profile: bool = True
    context_window: int | None = None
    # Guardrails for its main model; None = no limit of Agent HQ's own.
    max_output_tokens: int | None = Field(default=None, ge=256, le=262_144)
    request_timeout_s: int | None = Field(default=None, ge=10, le=7200)
    request_timeout_auto: bool = False  # deadline from the model's measured speed
    scripts_with_tools: bool = False    # offer run_with_tools (needs a workbench)
    can_alert: bool = False             # offer send_alert: ping you on your notification channels
    max_requests: int | None = Field(default=None, ge=5, le=1000)
    fresh_start: int | None = Field(default=None, ge=0, le=1000)
    # Standing goals it works on at once (its WIP limit); 0 = it takes no goals.
    goal_wip: int = Field(default=1, ge=0, le=10)
    # Parallel next actions per goal: itself plus sub-agents (needs sub-agents on); 1 = no team.
    goal_team_size: int = Field(default=1, ge=1, le=10)
    # Next actions: auto | always | off (app/nextactions.py)
    next_actions: str = "auto"
    # A task from inside another agent's plan: decide | one_run (app/nextactions.py)
    from_plan: str = "decide"
    launch_check: str = "off"
    voice: str = Field(default="", max_length=120, pattern=r"^[\w .:-]*$")  # read aloud in (app/speech.py); "" = the default
    voice_model: str = Field(default="", max_length=200, pattern=r"^[\w .:/@+-]*$")  # that speaks it; "" = the voice's own
    # The model that answers in voice mode; "" = its own (app/spoken.py).
    talk_provider_id: str | None = None
    talk_model: str = ""
    # How voice behaves in its chats, unless a chat says otherwise.
    read_aloud: bool = False
    read_brief: bool = False
    send_speech: bool = False
    talk_updates: bool = True


LIMIT_RANGES = {"concurrent": (1, 10), "per_task": (1, 20), "per_day": (1, 200),
                "max_minutes": (1, 240), "max_requests": (1, 500)}


def _check_limits(s: Session, body: AgentIn) -> dict[str, Any]:
    lim = {**default_subagent_limits(), **(body.subagent_limits or {})}
    for k, (lo, hi) in LIMIT_RANGES.items():
        try:
            v = int(lim[k])
        except (TypeError, ValueError):
            raise HTTPException(422, f"sub-agent limit {k} must be a number") from None
        if not lo <= v <= hi:
            raise HTTPException(422, f"sub-agent limit {k} must be between {lo} and {hi}")
        lim[k] = v
    models = []
    for m in lim.get("models") or []:
        if not (m or {}).get("model"):
            continue
        if m.get("provider_id") and not s.get(ModelProvider, m["provider_id"]):
            raise HTTPException(422, "a sub-agent model's provider no longer exists")
        models.append({"provider_id": m.get("provider_id"), "model": m["model"]})
    lim["models"] = models
    ids = lim.get("tool_server_ids")
    if ids is not None:
        # Only tools the agent has itself.
        lim["tool_server_ids"] = [i for i in ids if i in body.tool_server_ids]
    return {k: lim[k] for k in default_subagent_limits()}


def _apply_resources(s: Session, agent_id: str | None, body: AgentIn) -> None:
    """A desktop or workbench resource comes whole (all its servers), a dedicated one only
    to its own agent, and a desktop fills in the viewer URL (app/resources.py)."""
    from .. import resources

    body.tool_server_ids = resources.check_agent_tools(s, agent_id, body.tool_server_ids)
    body.desktop_url = resources.desktop_url_for(s, body.tool_server_ids, body.desktop_url)


def _clear_other_defaults(s: Session, keep_id: str) -> None:
    for a in s.exec(select(AgentDef).where(AgentDef.is_default == True)).all():  # noqa: E712
        if a.id != keep_id:
            a.is_default = False
            s.add(a)


def _check_provider(s: Session, body: AgentIn) -> None:
    if body.vision_same_model:  # it follows the agent's own model; don't keep a leftover choice
        body.vision_provider_id, body.vision_model = None, ""
    for pid, model, what in ((body.provider_id, body.model, "model"),
                             (body.vision_provider_id, body.vision_model, "vision model"),
                             (body.fallback_provider_id, body.fallback_model, "fallback model"),
                             (body.talk_provider_id, body.talk_model, "voice mode model")):
        if pid and not s.get(ModelProvider, pid):
            raise HTTPException(422, "model provider not found")
        # A provider with no model chosen fails at run time ("no model selected").
        if pid and not model.strip():
            raise HTTPException(422, f"choose a {what} from the provider's list (or set its provider to none)")
    from ..thinking import LEVELS

    from ..deliveries import LAUNCH_MODES
    from ..nextactions import FROM_PLAN_MODES, MODES

    if body.next_actions not in MODES:
        raise HTTPException(422, "next_actions must be one of: " + ", ".join(MODES))
    if body.from_plan not in FROM_PLAN_MODES:
        raise HTTPException(422, "from_plan must be one of: " + ", ".join(FROM_PLAN_MODES))
    if body.launch_check not in LAUNCH_MODES:
        raise HTTPException(422, "launch_check must be one of: " + ", ".join(LAUNCH_MODES))
    if (body.thinking or "") not in LEVELS:
        raise HTTPException(422, "thinking must be one of: " + ", ".join(l or "(model default)" for l in LEVELS))
    if body.plan_thinking is not None and body.plan_thinking not in LEVELS:
        raise HTTPException(422, "plan_thinking must be one of: " + ", ".join(l or "(model default)" for l in LEVELS))
    if body.vision_coords not in ("relative_1000", "pixels"):
        raise HTTPException(422, "vision_coords must be relative_1000 or pixels")


def _check_name(s: Session, name: str, own_id: str | None = None) -> None:
    if not name.strip():
        raise HTTPException(422, "name is required")
    other = s.exec(select(AgentDef).where(AgentDef.name == name)).first()
    if other and other.id != own_id:
        raise HTTPException(409, f"an agent named '{name}' already exists")


@router.get("", response_model=list[AgentDef])
def list_agents(include_subagents: bool = False, s: Session = Depends(get_session)):
    """Your agents. Sub-agents (temporary, made by agents) only with include_subagents."""
    q = select(AgentDef).order_by(AgentDef.name)
    if not include_subagents:
        q = q.where(AgentDef.is_subagent == False)  # noqa: E712
    return s.exec(q).all()


@router.post("", response_model=AgentDef, status_code=201)
def create_agent(body: AgentIn, s: Session = Depends(get_session)):
    _check_name(s, body.name)
    _check_provider(s, body)
    _apply_resources(s, None, body)
    a = AgentDef(**{**body.model_dump(), "subagent_limits": _check_limits(s, body)})
    s.add(a)
    if a.is_default:
        _clear_other_defaults(s, a.id)
    s.commit()
    s.refresh(a)
    return a


@router.get("/export")
def export_agents(s: Session = Depends(get_session)) -> dict[str, Any]:
    """Portable JSON: providers, delegates and tools are referenced by name, not ID.
    Provider API keys and ChatGPT sign-ins are never exported. Avatars are included as base64."""
    from .avatars import export_avatar

    agents = s.exec(select(AgentDef).where(AgentDef.is_subagent == False)).all()  # noqa: E712
    servers = s.exec(select(ToolServer)).all()
    providers = s.exec(select(ModelProvider)).all()
    by_id = {a.id: a.name for a in agents}
    srv_by_id = {t.id: t.name for t in servers}
    prov_by_id = {p.id: p.name for p in providers}
    return {
        "providers": [p.model_dump(exclude={"id", "created_at", "api_key", "oauth"}) for p in providers],
        # A resource's servers travel as plain servers: its container is this host's.
        "tool_servers": [t.model_dump(exclude={"id", "created_at", "resource_id"}) for t in servers],
        "agents": [
            {**a.model_dump(exclude={"id", "created_at", "updated_at", "tool_server_ids", "delegates",
                                     "provider_id", "vision_provider_id", "fallback_provider_id", "talk_provider_id",
                                     "avatar_version", "avatar_animated", "subagent_limits",
                                     "is_subagent", "parent_agent_id", "spawned_by_job_id",
                                     "expires_at", "retired"}),
             "subagent_limits": _portable_limits(a, prov_by_id, srv_by_id),
             "avatar": export_avatar(s, a.id),
             "provider": prov_by_id.get(a.provider_id),
             "vision_provider": prov_by_id.get(a.vision_provider_id),
             "fallback_provider": prov_by_id.get(a.fallback_provider_id),
             "talk_provider": prov_by_id.get(a.talk_provider_id),
             "tools": [srv_by_id[i] for i in a.tool_server_ids if i in srv_by_id],
             "delegates": ["*" if d == "*" else by_id.get(d, d) for d in a.delegates]}
            for a in agents
        ],
        "subscriptions": [
            {**sub.model_dump(exclude={"id", "created_at", "agent_id", "thread_id"}),
             "agent": by_id.get(sub.agent_id, sub.agent_id)}
            for sub in s.exec(select(Subscription)).all()
        ],
    }


def _portable_limits(a: AgentDef, prov_by_id: dict, srv_by_id: dict) -> dict[str, Any]:
    lim = {**default_subagent_limits(), **(a.subagent_limits or {})}
    lim["models"] = [{"provider": prov_by_id.get(m.get("provider_id")), "model": m.get("model")}
                     for m in lim.get("models") or []]
    ids = lim.pop("tool_server_ids", None)
    lim["tools"] = None if ids is None else [srv_by_id[i] for i in ids if i in srv_by_id]
    return lim


def _local_limits(lim: dict[str, Any] | None, providers: dict, servers: dict) -> dict[str, Any]:
    lim = dict(lim or {})
    lim["models"] = [{"provider_id": providers.get(m.get("provider")) if m.get("provider") else m.get("provider_id"),
                      "model": m.get("model")} for m in lim.get("models") or [] if m.get("model")]
    if "tools" in lim:
        tools = lim.pop("tools")
        lim["tool_server_ids"] = None if tools is None else [servers[n] for n in tools if n in servers]
    return {**default_subagent_limits(), **lim}


@router.post("/import")
def import_agents(body: dict[str, Any], s: Session = Depends(get_session)) -> dict[str, int]:
    """Create or update providers/agents/tool servers/subscriptions from an export.
    Matches on name. Stored provider API keys and ChatGPT sign-ins are kept."""
    for pdata in body.get("providers", []):
        existing = s.exec(select(ModelProvider).where(ModelProvider.name == pdata["name"])).first()
        row = existing or ModelProvider(name=pdata["name"])
        for k, v in pdata.items():
            if k not in ("api_key", "oauth", "id", "created_at") and hasattr(row, k):
                setattr(row, k, v)
        s.add(row)
    s.commit()
    providers = {p.name: p.id for p in s.exec(select(ModelProvider)).all()}
    for t in body.get("tool_servers", []):
        existing = s.exec(select(ToolServer).where(ToolServer.name == t["name"])).first()
        row = existing or ToolServer(name=t["name"],
                                     approval_rules=approvals.starting_rules(bool(t.get("desktop"))))
        for k, v in t.items():
            if k not in ("id", "created_at", "resource_id") and hasattr(row, k):
                setattr(row, k, v)
        s.add(row)
    s.commit()
    servers = {t.name: t.id for t in s.exec(select(ToolServer)).all()}

    pending = []
    for a in body.get("agents", []):
        existing = s.exec(select(AgentDef).where(AgentDef.name == a["name"])).first()
        row = existing or AgentDef(name=a["name"])
        for k, v in a.items():
            if k not in ("tools", "delegates", "provider", "provider_id", "vision_provider",
                         "vision_provider_id", "fallback_provider", "fallback_provider_id",
                         "talk_provider", "talk_provider_id",
                         "avatar", "avatar_version", "avatar_animated", "subagent_limits",
                         "is_subagent", "parent_agent_id", "spawned_by_job_id", "expires_at",
                         "retired") and hasattr(row, k):
                setattr(row, k, v)
        row.provider_id = providers.get(a.get("provider")) if a.get("provider") else None
        row.vision_provider_id = providers.get(a.get("vision_provider")) if a.get("vision_provider") else None
        row.fallback_provider_id = (providers.get(a.get("fallback_provider"))
                                    if a.get("fallback_provider") else None)
        row.talk_provider_id = providers.get(a.get("talk_provider")) if a.get("talk_provider") else None
        row.tool_server_ids = [servers[n] for n in a.get("tools", []) if n in servers]
        row.subagent_limits = _local_limits(a.get("subagent_limits"), providers, servers)
        row.updated_at = _now()
        s.add(row)
        if a.get("avatar"):
            import base64

            from .avatars import store_avatar
            s.flush()
            store_avatar(s, row, base64.b64decode(a["avatar"]["data_base64"]))
        pending.append((row, a.get("delegates", [])))
    s.commit()
    names = {a.name: a.id for a in s.exec(select(AgentDef)).all()}
    for row, delegates in pending:
        row.delegates = ["*" if d == "*" else names[d] for d in delegates if d == "*" or d in names]
        s.add(row)
    s.commit()
    subs = 0
    for sub in body.get("subscriptions", []):
        if sub.get("agent") not in names:
            continue
        existing = s.exec(select(Subscription).where(Subscription.name == sub["name"])).first()
        row = existing or Subscription(name=sub["name"], topic_filter=sub["topic_filter"],
                                       agent_id=names[sub["agent"]])
        for k, v in sub.items():
            if k != "agent" and hasattr(row, k):
                setattr(row, k, v)
        row.agent_id = names[sub["agent"]]
        s.add(row)
        subs += 1
    s.commit()
    return {"providers": len(body.get("providers", [])), "agents": len(pending),
            "tool_servers": len(body.get("tool_servers", [])), "subscriptions": subs}


@router.get("/thinking-support")
async def thinking_support(model: str = "", provider_id: str | None = None) -> dict[str, Any]:
    """Whether a thinking level reaches this provider + model, with a short note for the UI."""
    from .. import thinking

    return await thinking.support(provider_id or None, model)


@router.get("/{agent_id}", response_model=AgentDef)
def get_agent(agent_id: str, s: Session = Depends(get_session)):
    a = s.get(AgentDef, agent_id)
    if not a:
        raise HTTPException(404)
    return a


@router.put("/{agent_id}", response_model=AgentDef)
def update_agent(agent_id: str, body: AgentIn, s: Session = Depends(get_session)):
    a = s.get(AgentDef, agent_id)
    if not a:
        raise HTTPException(404)
    _check_name(s, body.name, agent_id)
    _check_provider(s, body)
    if a.is_subagent:
        raise HTTPException(409, "sub-agents are temporary and can't be edited")
    _apply_resources(s, agent_id, body)
    for k, v in {**body.model_dump(), "subagent_limits": _check_limits(s, body)}.items():
        setattr(a, k, v)
    a.updated_at = _now()
    s.add(a)
    if a.is_default:
        _clear_other_defaults(s, a.id)
    s.commit()
    s.refresh(a)
    return a


@router.delete("/{agent_id}", status_code=204)
def delete_agent(agent_id: str, s: Session = Depends(get_session)):
    a = s.get(AgentDef, agent_id)
    if not a:
        raise HTTPException(404)
    # Disable only, so old conversations and jobs stay readable. Deleting for good is
    # DELETE /{agent_id}/permanent, once the agent is disabled.
    a.enabled = False
    for other in s.exec(select(AgentDef)).all():
        if agent_id in other.delegates:
            other.delegates = [d for d in other.delegates if d != agent_id]
            s.add(other)
    s.add(a)
    s.commit()


@router.get("/{agent_id}/delete-plan")
def delete_plan(agent_id: str, s: Session = Depends(get_session)) -> dict[str, Any]:
    """What permanently deleting the agent would remove, and whether it can be deleted now."""
    from .. import agent_purge

    a = s.get(AgentDef, agent_id)
    if not a:
        raise HTTPException(404)
    return agent_purge.plan(s, a)


@router.delete("/{agent_id}/permanent", status_code=204)
async def purge_agent(agent_id: str, request: Request, s: Session = Depends(get_session)):
    """Permanently delete a disabled agent and everything that belongs only to it
    (see app/agent_purge.py). An enabled agent must be disabled first."""
    from .. import agent_purge

    a = s.get(AgentDef, agent_id)
    if not a:
        raise HTTPException(404)
    try:
        tids = agent_purge.purge(s, a)
    except agent_purge.PurgeRefused as e:
        raise HTTPException(409, str(e)) from None
    await agent_purge.forget_checkpoints(getattr(request.app.state, "runtime", None), tids)


@router.get("/{agent_id}/context")
async def agent_context(agent_id: str, request: Request):
    """The agent's context window (and where it came from), and how much of it its
    instructions take before any conversation."""
    from .. import context, video
    from ..runtime import load_agent

    try:
        agent = load_agent(agent_id)
    except Exception:
        raise HTTPException(404) from None
    window, source = await context.window_for(agent)
    detected = None
    if agent.provider_id:
        from .. import db

        with db.session() as s:
            p = s.get(ModelProvider, agent.provider_id)
        if p is not None:
            detected, _ = await context.detect_window(p, agent.model)
    watches = await video.watcher(agent)
    built = request.app.state.runtime.build_agent(agent, as_worker=False, window=window, can_watch=bool(watches))
    used = getattr(built, "ahq_instruction_tokens", 0)
    cfg = context.get_settings()
    return {"window": window, "source": source, "detected": detected, "set": agent.context_window,
            "video_model": watches[1] if watches else None,  # the one that watches videos for it
            "instruction_tokens": used, "reserve_tokens": cfg["reserve_tokens"],
            "reply_tokens": getattr(built, "ahq_reply_room", 0),
            "room_for_conversation": max(0, int((window - getattr(built, "ahq_reply_room", 0)) * cfg["trigger_ratio"])
                                         - used - cfg["reserve_tokens"])}
