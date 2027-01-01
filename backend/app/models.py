"""Database tables.

Everything that defines an agent lives here as data. No agent name, role or
capability appears anywhere in the code: the web UI creates and edits these
rows, and the runtime builds agents from them on every run.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from sqlalchemy import JSON, Column, LargeBinary, Text, UniqueConstraint, false
from sqlmodel import Field, SQLModel

from .sealing import SealedJSON, SealedStr


def _id() -> str:
    return uuid.uuid4().hex[:12]


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProviderKind(str, Enum):
    ollama = "ollama"                        # Ollama server (models listed from /api/tags)
    openai = "openai"                        # OpenAI
    openai_compatible = "openai_compatible"  # vLLM, LM Studio, LiteLLM, llama.cpp server, ...
    anthropic = "anthropic"                  # Anthropic
    chatgpt = "chatgpt"                      # your ChatGPT Plus/Pro plan, via Sign in with ChatGPT
    grok = "grok"                            # your SuperGrok / X Premium+ plan, via Sign in with xAI


class ModelProvider(SQLModel, table=True):
    """Somewhere models come from. Agents pick a provider, then one of its models."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, unique=True)
    kind: ProviderKind = ProviderKind.ollama
    # Ollama: http://host:11434   OpenAI-compatible: http://host:8000/v1   Others: optional override
    base_url: str | None = None
    # Optional. Empty = workers use the provider's usual environment variable
    # (OPENAI_API_KEY, ANTHROPIC_API_KEY). Never returned by the API; encrypted at rest.
    api_key: str | None = Field(default=None, sa_column=Column(SealedStr))
    # ChatGPT and Grok plan providers: the sign-in's tokens (and for ChatGPT, its client
    # registration and granted scopes). Never returned by the API; encrypted at rest.
    oauth: dict[str, Any] | None = Field(default=None, sa_column=Column(SealedJSON))
    # Slots: at most this many model requests to this provider at once, across every
    # worker (0 = no limit). Extra requests wait their turn. Use it to keep a GPU box from
    # being swamped when several agents and sub-agents run together.
    max_concurrent: int = 0
    # The server loads one model at a time (one GPU, a model router): its slots all go to
    # whichever model is running, and a request for another model waits until that model's
    # requests are done (app/slots.py). Off: any mix of models shares the slots.
    one_model_at_a_time: bool = False
    # Per-model slots: {model: n} replaces max_concurrent for that model (Basalt 0.7.1:
    # Inkling 4, Gemma 2, Qwen4 1). With one model at a time, the running model gets its own
    # number; otherwise a model's requests are held to n, within the provider's limit.
    model_max_concurrent: dict[str, int] | None = Field(default=None, sa_column=Column(JSON))
    # Per-model context windows: {model: tokens}, what the server holds for each model (a
    # router whose models each run with their own context size: Basalt's qwen4 65,536).
    # Set on the Models page, or saved by Agent HQ from a refusal that states the limit
    # (app/context.py). Used for any agent on that model whose own window is blank.
    model_context_windows: dict[str, int] | None = Field(default=None, sa_column=Column(JSON))
    enabled: bool = True
    created_at: datetime = Field(default_factory=_now)


class SubagentMode(str, Enum):
    off = "off"          # can't create sub-agents
    ask = "ask"          # may ask you; spawns only within limits you approve
    allowed = "allowed"  # may spawn within its own limits (set in the agent's settings)


def default_subagent_limits() -> dict[str, Any]:
    return {
        "concurrent": 1,      # sub-agents of this agent alive at once
        "per_task": 2,        # sub-agents per job (one turn or one delegated task)
        "per_day": 5,         # sub-agents per day (UTC)
        "max_minutes": 10,    # a sub-agent's run is stopped after this long
        "max_requests": 25,   # model requests a sub-agent may make
        # [{"provider_id", "model"}] sub-agents may run on. Empty = the agent's own model.
        "models": [],
        # Tool servers sub-agents may use: a subset of the agent's own. None = all of them.
        "tool_server_ids": None,
    }


class LearningMode(str, Enum):
    off = "off"          # no skill proposals from this agent
    propose = "propose"  # proposals wait for your approval (the default)
    auto = "auto"        # proposals are applied at once; you're told


class AgentDef(SQLModel, table=True):
    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, unique=True)
    # Shown to other agents when they decide whom to delegate to.
    description: str = Field(default="", sa_column=Column(Text, default=""))
    # How teammates refer to this agent, e.g. "he/him", "she/her", "they/them".
    pronouns: str = ""
    # The system instructions for this agent.
    instructions: str = Field(default="", sa_column=Column(Text, default=""))
    # The model provider (a ModelProvider row) and a model name it offers, e.g. "qwen3:14b".
    # With no provider, `model` is a raw PydanticAI spec such as "openai:gpt-4.1" (advanced).
    provider_id: str | None = Field(default=None, foreign_key="modelprovider.id")
    model: str = ""
    # Optional vision model. When set, the agent never sees screenshots itself: it gets
    # look / locate / click_on tools, and this model looks at the screen for it.
    vision_provider_id: str | None = Field(default=None, foreign_key="modelprovider.id")
    vision_model: str = ""
    # The agent's own model is its vision model too, whatever it is set to (the two fields
    # above are then unused; see llm.vision_ref). It still looks through the same tools.
    vision_same_model: bool = False
    # How the vision model reports positions: "relative_1000" (0-1000 scale, Qwen-VL
    # family, Holo) or "pixels" (absolute pixels of the image it was given, UI-TARS).
    vision_coords: str = "relative_1000"
    # Re-check each located point on a zoomed-in crop (slower, more accurate).
    vision_zoom: bool = True
    # Image attachments go straight to this agent's own model (it must be multimodal).
    # Off: the agent asks its vision model about them with look_at_attachment instead.
    sees_images: bool = False
    # Optional fallback model, used when the main model fails or the agent escalates.
    fallback_provider_id: str | None = Field(default=None, foreign_key="modelprovider.id")
    fallback_model: str = ""
    # How much the model reasons before it answers (see app/thinking.py): "" = the model's
    # own default, "off", "on" (the provider's default effort), or an effort level:
    # minimal, low, medium, high, xhigh, max. Applies to the fallback model too.
    thinking: str | None = ""
    # How much it reasons when planning next actions and revising the plan (same values;
    # None = high). Planning is one short request per task that every step depends on, so it
    # gets more than the steps: on Basalt's qwen4, high is about eight times low's reasoning.
    plan_thinking: str | None = None
    # Which worker pool runs this agent. Workers subscribe to one or more pools, so
    # this is how you pin an agent to a machine (e.g. the host next to its desktop).
    pool: str = "default"
    # IDs of ToolServer rows this agent may use.
    tool_server_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # IDs of agents this agent may delegate to. ["*"] means every enabled agent.
    delegates: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Optional URL of this agent's desktop viewer (KasmVNC/noVNC), shown in the UI.
    desktop_url: str | None = None
    # The agent new chats open with, if any. Purely a UI default.
    is_default: bool = False
    # Use long-term memory: recall before each job, memory tools, automatic capture.
    memory_enabled: bool = True
    # Bumped on every avatar upload; 0 = no avatar. The UI uses it to bust image caches.
    avatar_version: int = 0
    avatar_animated: bool = False
    use_profile: bool = True  # put your profile (Settings → Profile) in its instructions
    # Context window in tokens (None = ask the provider; see app/context.py).
    context_window: int | None = None
    # Guardrails for its main model (not the fallback), so a stuck local model fails fast
    # and hands over instead of running on: the most tokens one model response may generate,
    # thinking included (None = the server's default), and a deadline in seconds for one
    # model request, every SDK retry included (None = the client's default).
    max_output_tokens: int | None = None
    request_timeout_s: int | None = None
    # Automatic request time limit: each request's deadline comes from the model's measured
    # speed (reading the prompt plus writing max_output_tokens, with headroom; app/speed.py).
    # request_timeout_s is then only the starting value, until the speed is known.
    request_timeout_auto: bool = False
    # Scripts with tools: offer run_with_tools, a Python script on its workbench that calls
    # its other tools (through the same approval rules), so a many-call job takes one turn.
    scripts_with_tools: bool = False
    # The most model requests one run may make (None = PydanticAI's default, 50). A coding
    # agent working through a big task makes many small ones (write, run, read, edit).
    max_requests: int | None = None
    # Requests in a row of only looking (reading, searching, running code, with nothing
    # changed, noted or handed over) before a run takes stock and starts fresh on the same
    # model (app/takestock.py). Also how many without making or changing a file before an
    # agent that can is reminded to. None = AHQ_FRESH_START (40), 0 = never.
    fresh_start: int | None = None
    # Skills: whether this agent may propose new skills or improvements (see app/skills.py).
    learning_mode: LearningMode = LearningMode.propose
    # Sub-agents: off (default), ask (needs your approval), allowed (within limits).
    subagent_mode: SubagentMode = SubagentMode.off
    subagent_limits: dict[str, Any] = Field(default_factory=default_subagent_limits,
                                            sa_column=Column(JSON))
    # Alerts: offer send_alert, which pings you on your notification channels (Telegram,
    # Discord, MQTT; Settings → Notifications). Replying to an alert continues its conversation.
    can_alert: bool = False
    # Standing goals (app/workitems.py): how many goals it works on at once (its WIP limit).
    # 0 = it takes no goals.
    goal_wip: int = 1
    # How many of a goal's next actions may be in progress at once: its own one, plus
    # sub-agents working the others (a self-forming team). Needs sub-agents on; 1 = no team.
    goal_team_size: int = 1
    # Next actions (app/nextactions.py): auto (a big request is broken into steps worked
    # one at a time; quick ones run as before), always (plan all but chit-chat), off.
    next_actions: str = "auto"
    # A task delegated from inside another agent's next action: decide (its planner decides,
    # told the task is already a step of a plan) or one_run (always worked as one run).
    from_plan: str = "decide"
    # Launch check (app/deliveries.py): a program it sends from its workbench is built and
    # started there first. off, flag (sent either way, marked) or block (goes back to the
    # agent until it starts). It runs the program without an approval card.
    launch_check: str = "off"
    # The voice its replies are read aloud in (app/speech.py); empty = the default voice.
    voice: str = ""
    # The speech server's model that speaks it, where a voice has several; empty = the voice's own.
    voice_model: str = ""
    # The model that answers in voice mode, where a quick answer counts (spoken.for_talking).
    # Empty = its own model. No foreign key: SQLite would have to rebuild the table for it.
    talk_provider_id: str | None = None
    talk_model: str = ""
    # How voice behaves in its chats, unless you change it in the chat: read new replies aloud,
    # only the start of long ones, send what you say without a look first, and short updates
    # while it works in voice mode. The page does these (frontend/src/app/chat-voice.ts).
    read_aloud: bool = False
    read_brief: bool = False
    send_speech: bool = False
    talk_updates: bool = True
    # Set on sub-agents themselves: temporary agents created by another agent for one task.
    # They are hidden from agent lists, can't delegate or spawn, and retire when done.
    is_subagent: bool = Field(default=False, index=True)
    parent_agent_id: str | None = Field(default=None, index=True)
    spawned_by_job_id: str | None = None
    expires_at: datetime | None = None
    retired: bool = False
    enabled: bool = True
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class AgentAvatar(SQLModel, table=True):
    """An agent's avatar image, stored in the database so every machine sees it."""

    agent_id: str = Field(foreign_key="agentdef.id", primary_key=True)
    content_type: str
    data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    # First frame as a small PNG, for when animation is turned off.
    still: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    width: int = 0
    height: int = 0
    frames: int = 1
    updated_at: datetime = Field(default_factory=_now)


class Transport(str, Enum):
    http = "http"    # streamable HTTP / SSE URL
    stdio = "stdio"  # local command launched by the worker running the agent


class ToolServer(SQLModel, table=True):
    """An MCP server. Adding a capability = registering one of these."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, unique=True)
    description: str = ""
    transport: Transport = Transport.http
    url: str | None = None
    command: str | None = None
    args: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    env: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    # Prefix tool names with the server name to avoid collisions between servers.
    prefix_tools: bool = True
    # This server drives an agent desktop. Its tools pause while you have control of the
    # desktop, and agents using it get the ask_user_to_take_over tool.
    desktop: bool = False
    # Approvals, per tool: {"run_shell": "ask", "*": "allow"} with modes allow | ask | block.
    # A tool with no rule (and no "*") uses what the server suggests in the tool's MCP
    # metadata ("agent_hq/approval"), else allow. "*" can also be "ask_changes": the server's
    # suggestion, else allow if the tool is marked read-only, else ask.
    approval_rules: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    # Evals: tools that may run for real in a test when a case has no recording for the call
    # ({"list_vms": true}); unset tools follow the server's read-only hint. Only tools set to
    # Allow ever run in a test.
    eval_live: dict[str, bool] = Field(default_factory=dict, sa_column=Column(JSON))
    # Tools agents see (server's own names); empty = all. Keeps big servers usable by small
    # local models: hidden tools aren't listed to the model at all (a blocked one still is).
    shown_tools: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # You know this server only reads (e.g. gitea-mcp --read-only): every tool counts as
    # read-only, as if it carried readOnlyHint (webhook caution, Safe in tests).
    read_only: bool = False
    # Every agent gets this server without ticking it (MQTT, web reader: tools that aren't
    # anyone's in particular). Desktops and workbenches can't be: they are resources.
    all_agents: bool = False
    # Set when the server belongs to a Resource (a desktop or workbench Agent HQ manages).
    # Assigning the resource to an agent ticks its servers; deleting it removes them.
    resource_id: str | None = Field(default=None, index=True)
    # HTTP headers sent to an HTTP server, e.g. {"Authorization": "Bearer ..."}. Values are
    # encrypted at rest when AHQ_SECRET_KEY is set (see webhooks.seal).
    headers: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    # Added from the MCP server catalog: the registry's server name and version.
    catalog_name: str | None = None
    catalog_version: str | None = None
    enabled: bool = True
    created_at: datetime = Field(default_factory=_now)


class Resource(SQLModel, table=True):
    """A desktop, workbench, package server or lab tools instance: a container per
    resource, with the tool servers it serves.

    Dedicated: one agent's own. Shared: several agents use it (a shared desktop is used
    by one conversation at a time, see app/resources.py). Who has it is the agents whose
    tool_server_ids include its servers.
    """

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, unique=True)  # desktop-2, workbench-3: its network name
    kind: str = "desktop"        # desktop | workbench | package | lab
    scope: str = "dedicated"     # dedicated | shared
    description: str = ""
    # Created by Agent HQ (it can start, stop, delete and recreate the container), or
    # adopted from docker-compose.yml (compose owns the container until you take it over).
    managed: bool = True
    container: str = ""          # Docker container name
    # Workbench and package server: reach the internet and LAN directly, not just PyPI via
    # the egress proxy.
    network_access: bool = False
    # Workbench and package server: what it may reach through the egress proxy besides the defaults
    # (deploy/egress/egress_proxy.py: "host", "*.domain", "host:port", "10.0.0.0/24:443"),
    # and the token it signs in to the proxy with.
    egress_rules: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    egress_token: str = ""
    # Desktop and workbench: the bearer token its tool servers ask for, so only Agent HQ can
    # call them (app/resources.py, sync_token). Encrypted at rest.
    mcp_token: str | None = Field(default=None, sa_column=Column(SealedStr))
    # Package server only (from the MCP server catalog): what it runs and with what.
    # {"registry": "npm"|"pypi", "identifier", "version", "args": [...], "env": {name: value
    # (encrypted)}, "token": bearer token (encrypted), "catalog_name", "catalog_version"}
    package: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    # Lab tools instance only (app/lab.py): {"integrations": [...], "access": "read"|"write",
    # "env": {credential name: value (secrets encrypted)}, "token": bearer token (encrypted)}
    lab: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = "new"          # new | running | stopped | missing | error
    error: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class Skill(SQLModel, table=True):
    """Written-down know-how: when to use it, the steps, the pitfalls. Versioned."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, sa_column_kwargs={"unique": True})  # slug, e.g. check_pve_backups
    title: str = ""
    when_to_use: str = Field(default="", sa_column=Column(Text, default=""))
    body: str = Field(default="", sa_column=Column(Text, default=""))  # the procedure (markdown)
    tools: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # tools it relies on
    script: str | None = None  # a saved workbench script it uses, if any
    # Files that come with it (Agent Skills folders: scripts/, references/, assets/):
    # [{path, content, encoding: "utf-8" | "base64"}]. Agents read them with read_skill_file.
    files: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    # SKILL.md frontmatter Agent HQ has no field for (license, compatibility, metadata, ...),
    # kept so an imported skill exports unchanged.
    frontmatter: dict = Field(default_factory=dict, sa_column=Column(JSON))
    # Where an imported skill came from (a file name, a Git URL); blank if written here.
    origin: str = Field(default="", sa_column_kwargs={"server_default": ""})
    # team = every agent; agent = only agent_id
    scope: str = Field(default="team", index=True)
    agent_id: str | None = Field(default=None, index=True)
    # active | archived (agents don't see it; restore it any time). Older rows say "retired",
    # which means archived.
    status: str = Field(default="active", index=True)
    archived_at: datetime | None = None
    archived_reason: str = Field(default="", sa_column=Column(Text, default=""))
    version: int = 1
    created_by: str = ""
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class SkillVersion(SQLModel, table=True):
    """Every version of every skill, for history and rollback."""

    id: str = Field(default_factory=_id, primary_key=True)
    skill_id: str = Field(index=True)
    version: int
    title: str = ""
    when_to_use: str = Field(default="", sa_column=Column(Text, default=""))
    body: str = Field(default="", sa_column=Column(Text, default=""))
    tools: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    script: str | None = None
    files: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    frontmatter: dict = Field(default_factory=dict, sa_column=Column(JSON))
    created_by: str = ""
    note: str = Field(default="", sa_column=Column(Text, default=""))  # why it changed
    created_at: datetime = Field(default_factory=_now)


class SkillProposal(SQLModel, table=True):
    """An agent proposing a new skill or a change to one."""

    id: str = Field(default_factory=_id, primary_key=True)
    skill_id: str | None = Field(default=None, index=True)  # set = a revision of that skill
    name: str = ""
    title: str = ""
    when_to_use: str = Field(default="", sa_column=Column(Text, default=""))
    body: str = Field(default="", sa_column=Column(Text, default=""))
    tools: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    script: str | None = None
    files: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    frontmatter: dict = Field(default_factory=dict, sa_column=Column(JSON))
    scope: str = "team"
    reason: str = Field(default="", sa_column=Column(Text, default=""))
    # agent (propose_skill) | reflection | document | import (a SKILL.md, folder, zip or Git
    # repo you imported) | curator (the scheduled skill review)
    source: str = "agent"
    origin: str = ""  # import: where it came from
    # save (a new skill or a new version) | archive (skill_id is archived) | merge (save into
    # skill_id, then archive the skills in merge_ids)
    action: str = "save"
    merge_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Evals: the run that tested this change, and its numbers.
    eval_run_id: str | None = None
    eval_summary: dict = Field(default_factory=dict, sa_column=Column(JSON))
    agent_id: str = Field(index=True)
    agent_name: str = ""
    thread_id: str | None = None
    job_id: str | None = None
    base_version: int | None = None  # the version a revision was written against
    # pending | approved | rejected | applied (auto mode)
    status: str = Field(default="pending", index=True)
    note: str = Field(default="", sa_column=Column(Text, default=""))
    message_id: str | None = None
    created_at: datetime = Field(default_factory=_now)
    decided_at: datetime | None = None
    # rejected: when an agent was given your note (it tried to propose the same thing again)
    told_at: datetime | None = None


class SkillReview(SQLModel, table=True):
    """A run of the skill review (app/skill_upkeep.py): a model looks over every skill, how
    much it's used and how it's rated, and proposes merges, rewrites and archiving."""

    id: str = Field(default_factory=_id, primary_key=True)
    trigger: str = "schedule"  # schedule | manual
    status: str = Field(default="running", index=True)  # running | done | failed
    model: str = ""
    summary: str = Field(default="", sa_column=Column(Text, default=""))
    error: str | None = None
    proposal_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    started_at: datetime = Field(default_factory=_now, index=True)
    finished_at: datetime | None = None


class SkillUse(SQLModel, table=True):
    """An agent loading a skill during a job, and how that job turned out."""

    id: str = Field(default_factory=_id, primary_key=True)
    skill_id: str = Field(index=True)
    version: int = 1
    agent_id: str = ""
    job_id: str | None = Field(default=None, index=True)
    thread_id: str | None = None
    outcome: str = Field(default="pending", index=True)  # pending | done | partial | failed
    rating: str | None = None  # your rating of the reply that came out of the job: up | down
    at: datetime = Field(default_factory=_now)


class KnowledgeCollection(SQLModel, table=True):
    """A shelf in the knowledge library: documents from one or more sources, readable by
    the agents you choose (none chosen = every agent)."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True)
    description: str = Field(default="", sa_column=Column(Text, default=""))
    agent_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    auto_recall: bool = True   # matching excerpts come up by themselves, like memories
    # Your own material (your notes, runbooks, vault, shares)? Only your own collections come up
    # by themselves; outside content (web pages, other people's repos) is searched when needed
    # and marked as outside in results. None = decided from its sources (knowledge.is_own).
    own_content: bool | None = None
    enabled: bool = True
    # Which agents may suggest documents for this collection (you approve each one):
    # "off", "all" (every agent that can read it) or "chosen" (proposer_agent_ids).
    proposals: str = "off"
    proposer_agent_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class KnowledgeSource(SQLModel, table=True):
    """Where a collection's documents come from: uploaded files, a web page, a Git repo
    (an Obsidian vault pushed with the Obsidian Git plugin, runbooks, docs), or a network
    share on your NAS (SMB, or a mounted NFS export)."""

    id: str = Field(default_factory=_id, primary_key=True)
    collection_id: str = Field(index=True)
    kind: str = "upload"  # upload | url | git | share | agent (documents agents suggested, that you approved)
    name: str = ""
    url: str | None = None          # web page, the repo's clone URL, or the share (smb://… or /shares/…)
    branch: str = ""                # git: blank = the repo's default branch
    username: str = ""              # git: the account the token belongs to; share: the SMB user
    # git: access token; share: SMB password (never sent back to the browser; encrypted at rest)
    token: str | None = Field(default=None, sa_column=Column(SealedStr))
    include: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    exclude: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    obsidian: bool = False          # understand frontmatter, #tags, [[links]]; obsidian:// links
    vault_name: str = ""            # for obsidian:// links (blank = the repo's name)
    refresh_minutes: int = 0        # check for changes this often (0 = only when you ask)
    status: str = Field(default="queued", index=True)  # queued | indexing | ready | error
    error: str | None = Field(default=None, sa_column=Column(Text))
    last_indexed_at: datetime | None = None
    last_commit: str = ""           # git: the commit read; share: how many files it found
    docs: int = 0
    chunks: int = 0
    created_at: datetime = Field(default_factory=_now)


class KnowledgeDoc(SQLModel, table=True):
    """One document (a note, a file, a page) as text."""

    id: str = Field(default_factory=_id, primary_key=True)
    source_id: str = Field(index=True)
    collection_id: str = Field(index=True)
    path: str = Field(index=True)   # path in the repo, file name, or URL
    title: str = ""
    link: str = ""                  # where to open it: obsidian://, the web page, the repo
    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    links: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # [[wikilinks]]
    text: str = Field(default="", sa_column=Column(Text, default=""))
    hash: str = ""
    indexed_hash: str = ""          # the text that its chunks and embeddings come from
    size: int = 0
    chunks: int = 0
    stored_file: str | None = None  # uploads: the original, under the data folder
    updated_at: datetime = Field(default_factory=_now)


class KnowledgeProposal(SQLModel, table=True):
    """An agent suggesting a document for a knowledge collection (Requests → Knowledge).

    Nothing reaches the library until you approve it. Approved documents go into the
    collection's "Suggested by agents" source, with a link back to the conversation.
    """

    id: str = Field(default_factory=_id, primary_key=True)
    collection_id: str = Field(index=True)
    title: str = ""
    text: str = Field(default="", sa_column=Column(Text, default=""))
    reason: str = Field(default="", sa_column=Column(Text, default=""))
    attachment_id: str | None = None   # when it came from a file in the conversation
    source: str = "tool"               # tool | reflection
    agent_id: str = Field(index=True)
    agent_name: str = ""
    thread_id: str | None = None
    job_id: str | None = None
    reflection_id: str | None = None
    message_id: str | None = None
    # The closest document already in the collection, when it looks like a near-duplicate.
    similar_doc_id: str | None = None
    similar_title: str = ""
    similar_score: float | None = None
    status: str = Field(default="pending", index=True)  # pending | approved | rejected
    note: str = ""
    doc_id: str | None = None          # the document it became (or replaced)
    created_at: datetime = Field(default_factory=_now)
    decided_at: datetime | None = None


class KnowledgeChunk(SQLModel, table=True):
    """A section of a document: what search finds and agents get as excerpts."""

    id: str = Field(default_factory=_id, primary_key=True)
    doc_id: str = Field(index=True)
    source_id: str = Field(index=True)
    collection_id: str = Field(index=True)
    ord: int = 0
    heading: str = ""               # "Backups › Proxmox › Verify jobs"
    text: str = Field(sa_column=Column(Text))
    embedding: list[float] | None = Field(default=None, sa_column=Column(JSON))  # without pgvector
    embedding_model: str | None = None


class JobTrace(SQLModel, table=True):
    """A job's tool calls with their full arguments and results (kept for a couple of weeks)
    so a reply can become a test case that replays them."""

    job_id: str = Field(primary_key=True)
    steps: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now, index=True)


class EvalCase(SQLModel, table=True):
    """A test: a request for an agent, checks its answer must pass, and the tool results
    recorded from the original job (replayed, so a test never touches your lab)."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = ""
    agent_id: str = Field(index=True)
    kind: str = "turn"   # turn (a chat message) | task (delegated work)
    prompt: str = Field(sa_column=Column(Text))
    context: str = Field(default="", sa_column=Column(Text, default=""))  # earlier conversation
    # [{"type": "rubric" | "contains" | "not_contains" | "tool_called" | "tool_not_called"
    #   | "skill_loaded", "value": "..."}]
    checks: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    recording: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    recording_partial: bool = False  # only abbreviated results were left to record
    skill_names: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    status: str = Field(default="draft", index=True)  # draft | active | archived
    source: str = "manual"  # manual | reply | feedback | correction
    source_job_id: str | None = Field(default=None, index=True)
    source_message_id: str | None = None
    thread_id: str | None = None
    last_passed: bool | None = None
    last_run_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class EvalRun(SQLModel, table=True):
    """A batch of test cases, run as they are, or with and without a skill change."""

    id: str = Field(default_factory=_id, primary_key=True)
    trigger: str = "manual"  # manual | proposal
    label: str = ""
    case_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    variants: list[str] = Field(default_factory=lambda: ["current"], sa_column=Column(JSON))
    proposal_id: str | None = Field(default=None, index=True)
    status: str = Field(default="queued", index=True)  # queued | running | done | failed
    # {"current": {"passed": 5, "total": 8}} or {"without": {...}, "with": {...}}
    summary: dict = Field(default_factory=dict, sa_column=Column(JSON))
    judge: str = ""
    error: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=_now, index=True)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class EvalResult(SQLModel, table=True):
    id: str = Field(default_factory=_id, primary_key=True)
    run_id: str = Field(index=True)
    case_id: str = Field(index=True)
    variant: str = "current"
    passed: bool = False
    reply: str = Field(default="", sa_column=Column(Text, default=""))
    # [{"check": {...}, "passed": bool, "note": "..."}]
    checks: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    calls: list[dict] = Field(default_factory=list, sa_column=Column(JSON))  # what it did, and how answered
    model: str = ""
    seconds: float = 0
    error: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=_now)


class ProfileProposal(SQLModel, table=True):
    """An agent suggesting an addition to your profile (Settings → Profile), from a reflection.
    Your profile goes into every agent's instructions, so changes always wait for you."""

    id: str = Field(default_factory=_id, primary_key=True)
    text: str = Field(sa_column=Column(Text))
    reason: str = Field(default="", sa_column=Column(Text, default=""))
    source: str = "reflection"
    agent_id: str = Field(index=True)
    agent_name: str = ""
    thread_id: str | None = None
    job_id: str | None = None
    reflection_id: str | None = None
    message_id: str | None = None
    status: str = Field(default="pending", index=True)  # pending | approved | rejected
    note: str = ""
    created_at: datetime = Field(default_factory=_now)
    decided_at: datetime | None = None


class Feedback(SQLModel, table=True):
    """Your 👍 / 👎 on an agent's reply, with an optional note (what it should have done)."""

    id: str = Field(default_factory=_id, primary_key=True)
    message_id: str = Field(index=True)
    thread_id: str = Field(index=True)
    job_id: str | None = Field(default=None, index=True)
    agent_id: str | None = Field(default=None, index=True)
    rating: str = "up"  # up | down
    comment: str = Field(default="", sa_column=Column(Text, default=""))
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class Reflection(SQLModel, table=True):
    """An agent looking back at a finished job to learn from it: new or better skills
    (as proposals, under its learning mode) and lessons for its memory."""

    id: str = Field(default_factory=_id, primary_key=True)
    job_id: str = Field(index=True)
    thread_id: str = Field(index=True)
    agent_id: str = Field(index=True)
    agent_name: str = ""
    # Why it's worth a look: ["failed", "6 tool calls", "you rated it down", ...]
    reasons: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # waiting | running | done | skipped | failed
    status: str = Field(default="waiting", index=True)
    due_at: datetime = Field(default_factory=_now, index=True)
    summary: str = Field(default="", sa_column=Column(Text, default=""))
    proposal_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    memory_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    profile_proposal_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    knowledge_proposal_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    model: str = ""
    error: str | None = Field(default=None, sa_column=Column(Text))
    created_at: datetime = Field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class ToolApproval(SQLModel, table=True):
    """A tool call waiting for (or decided by) you, under an "ask" approval rule."""

    id: str = Field(default_factory=_id, primary_key=True)
    agent_id: str = Field(index=True)
    agent_name: str = ""
    thread_id: str = Field(index=True)
    job_id: str | None = None
    server_id: str = Field(index=True)
    server_name: str = ""
    tool: str = Field(index=True)
    args: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    # pending | approved | denied | expired
    status: str = Field(default="pending", index=True)
    note: str = Field(default="", sa_column=Column(Text, default=""))
    # Why it asks when your rules would allow it, e.g. a webhook or MQTT message started the work.
    reason: str = ""
    # On approval: don't ask again for this tool, agent and conversation until then.
    remember_until: datetime | None = None
    message_id: str | None = None
    created_at: datetime = Field(default_factory=_now)
    decided_at: datetime | None = None


class Thread(SQLModel, table=True):
    """A conversation between you and one agent (the thread's owner), or a huddle: you and
    several agents (app/huddles.py)."""

    id: str = Field(default_factory=_id, primary_key=True)
    # The agent the conversation was started with. It never changes: its model-level
    # history stays under the conversation's own checkpoint key.
    agent_id: str = Field(foreign_key="agentdef.id", index=True)
    # Agents in the conversation, in the order they joined ([] = just agent_id).
    members: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Who answers a message that mentions nobody (None = agent_id).
    lead_agent_id: str | None = None
    # In a huddle, who answers a message that mentions nobody: "lead", or "router" (a model
    # picks the member it suits best, app/huddle_router.py).
    routing: str = "lead"
    # Set once a second agent joins, and kept: a huddle stays a huddle in the sidebar.
    huddle: bool = Field(default=False, index=True)
    title: str = "New conversation"
    created_at: datetime = Field(default_factory=_now)
    # When you or the agent last said something in it (None: nothing since it was made).
    updated_at: datetime | None = Field(default=None, index=True)
    # The schedule that made this chat for one of its runs (Schedule.conversation "new"), so
    # its older chats can be tidied away. Not a foreign key: the chat outlives the schedule.
    schedule_id: str | None = Field(default=None, index=True)
    # Set when you delete the chat: it leaves the sidebar and takes no new messages, but its
    # jobs, usage, traces and anything learned from it are kept (they reference it).
    deleted_at: datetime | None = Field(default=None, index=True)


class Schedule(SQLModel, table=True):
    """A task an agent runs on a schedule. Each run is a turn in a chat of its own, or in one
    chat the schedule keeps, so results show up in the sidebar like any chat."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str
    agent_id: str = Field(foreign_key="agentdef.id", index=True)
    task: str = Field(default="", sa_column=Column(Text, default=""))
    # hourly | daily | weekly | monthly | cron. The friendly fields below are kept so the
    # editor can show them again; `cron` is what actually drives the schedule.
    frequency: str = "daily"
    interval_hours: int = 1          # hourly: every N hours
    minute: int = 0
    hour: int = 9
    weekdays: list[int] = Field(default_factory=lambda: [1], sa_column=Column(JSON))  # 0=Sun … 6=Sat
    day_of_month: int = 1
    cron: str = "0 9 * * *"
    timezone: str = "UTC"            # IANA name, e.g. America/New_York
    enabled: bool = True
    skip_if_running: bool = True     # don't start a run while the previous one is still going
    # Where runs go: "new" (a chat for each run) or "same" (one chat for all of them).
    conversation: str = Field(default="same", sa_column_kwargs={"server_default": "same"})
    # With "new": how many run chats stay in the sidebar (0 = all), not counting ones you
    # wrote in, and whether a run is given the last one's reply.
    keep_chats: int = Field(default=14, sa_column_kwargs={"server_default": "14"})
    include_last: bool = Field(default=False, sa_column_kwargs={"server_default": false()})
    thread_id: str | None = None     # the chat of the latest run (created when it runs)
    next_run_at: datetime | None = Field(default=None, index=True)  # UTC
    last_run_at: datetime | None = None
    # Recent runs, newest first: [{at, job_id, trigger, skipped?}] (status comes from the job).
    runs: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now)


class Role(str, Enum):
    user = "user"
    agent = "agent"
    event = "event"  # delegation results, MQTT events, job reports, errors


class Message(SQLModel, table=True):
    """Human-readable transcript shown in the UI.

    The model-level history (tool calls etc.) lives in the LangGraph checkpoint.
    """

    id: str = Field(default_factory=_id, primary_key=True)
    thread_id: str = Field(foreign_key="thread.id", index=True)
    role: Role
    agent_id: str | None = None
    content: str = Field(sa_column=Column(Text, nullable=False))
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now)


class Attachment(SQLModel, table=True):
    """A file in a conversation: one you attached, or one an agent made or sent back.

    The bytes live in the database (like avatars), so workers on any machine can read
    them. Text is pulled out of documents once, when the file arrives.
    """

    id: str = Field(default_factory=_id, primary_key=True)
    thread_id: str = Field(foreign_key="thread.id", index=True)
    # The message it belongs to (None = uploaded, not sent yet; or made during a run
    # whose message isn't written yet).
    message_id: str | None = Field(default=None, index=True)
    source: str = "user"           # user | agent | workbench | desktop
    agent_id: str | None = None    # who made it, for agent files
    job_id: str | None = Field(default=None, index=True)  # the run that made it
    name: str
    mime: str = "application/octet-stream"
    kind: str = "file"             # image | video | document | text | file
    size: int = 0
    sha256: str = ""
    width: int = 0                 # images and videos
    height: int = 0
    data: bytes = Field(sa_column=Column(LargeBinary, nullable=False))
    text: str | None = Field(default=None, sa_column=Column(Text))  # extracted text, if any
    text_error: str = ""           # why there is no text, when extraction failed
    # Files agents send (app/deliveries.py): where it was in the workspace, what its launch
    # check found ({status, program, targets}), and, for a zip Agent HQ packed, what's in it.
    path: str = ""
    launch: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    bundle: list[dict[str, Any]] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    # What its README says that doesn't match the files sent ({problems}, app/readme_check.py).
    readme: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    created_at: datetime = Field(default_factory=_now)


class SpeechServer(SQLModel, table=True):
    """A speech server of your own whose voices agents can use (app/speech_servers.py)."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, unique=True)
    url: str                       # http://host:port, without /v1
    # Never returned by the API; encrypted at rest.
    api_key: str | None = Field(default=None, sa_column=Column(SealedStr))
    enabled: bool = True
    # What it said when last looked at.
    voices: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    model: str = ""                # its default one
    # [{id, default, loaded, clones, seconds, text, listens}]: seconds is the longest recording it can
    # use for a voice, text whether it needs what's said in it, listens whether it turns speech into
    # text. All but the first two are None on a server that doesn't say. Also live, only on one that
    # does: whether it gives the text while you talk.
    models: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    # {voice: {models: [id], default: id}}, on a server that says which models speak a voice.
    voice_models: dict = Field(default_factory=dict, sa_column=Column(JSON))
    saves_voices: bool = False     # keeps the voices added to it across restarts
    clones: bool = False           # makes voices from recordings
    listen_model: str = ""         # typed in: the model that listens, on a server that doesn't say
    error: str = ""
    checked_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)


class SpeechVoice(SQLModel, table=True):
    """A voice made from a recording of a person, who agreed to it (app/speech_servers.py)."""

    __table_args__ = (UniqueConstraint("server_id", "name"),)

    id: str = Field(default_factory=_id, primary_key=True)
    server_id: str = Field(foreign_key="speechserver.id", index=True)
    name: str                      # what the server calls it: in lowercase
    title: str = ""                # as it was typed, to show
    person: str                    # whose voice it is
    # Someone confirmed that the person agreed: who, and when.
    confirmed_by: str = ""
    confirmed_at: datetime = Field(default_factory=_now)
    transcript: str = Field(default="", sa_column=Column(Text, default=""))
    seconds: float = 0
    # Only while the server doesn't keep it itself. Never returned by the API.
    recording: bytes | None = Field(default=None, sa_column=Column(LargeBinary))
    created_at: datetime = Field(default_factory=_now)


class JobKind(str, Enum):
    turn = "turn"  # one turn of a conversation, run by the thread's owner agent
    task = "task"  # a delegated task, run by the assignee, returns a WorkResult


class JobStatus(str, Enum):
    queued = "queued"
    running = "running"
    done = "done"
    failed = "failed"


class Job(SQLModel, table=True):
    """A unit of work delivered to workers through a Valkey stream.

    Always remembers the conversation it came from, so results find their way back.
    """

    id: str = Field(default_factory=_id, primary_key=True)
    kind: JobKind = JobKind.task
    origin_thread_id: str = Field(foreign_key="thread.id", index=True)
    requester_agent_id: str | None = None  # None for turns started by you or an event
    assignee_agent_id: str
    parent_job_id: str | None = None
    task: str = Field(sa_column=Column(Text, nullable=False))
    # True: report the result into the origin thread when done (background delegation).
    background: bool = False
    # Delegation-chain context, so a job can run on any machine.
    depth: int = 0
    chain: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    pool: str = "default"
    # W3C traceparent of the span that queued this job, so tracing continues on the worker.
    trace_parent: str | None = None
    # Where a turn came from, e.g. {"kind": "mqtt", "topic": ..., "payload": ...}.
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    status: JobStatus = JobStatus.queued
    attempts: int = 0
    worker: str | None = None
    result: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    error: str | None = Field(default=None, sa_column=Column(Text))
    # The finished plan of a request worked as next actions (app/nextactions.py), kept for
    # good once Valkey's copy expires. SQL NULL for jobs that didn't plan.
    plan: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON(none_as_null=True)))
    created_at: datetime = Field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class SteeringMessage(SQLModel, table=True):
    """A message you sent while an agent was working, for the turn that was running
    (app/steering.py). The message itself is also in the transcript (message_id)."""

    id: str = Field(default_factory=_id, primary_key=True)
    job_id: str = Field(index=True)
    thread_id: str = Field(index=True)
    agent_id: str
    message_id: str
    # What the agent is given: the message, plus the list of any files sent with it.
    text: str = Field(sa_column=Column(Text, nullable=False))
    # The meta its turn gets if it ends up as a turn of its own (attachments, channel, ...).
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = "waiting"  # waiting | picked_up | queued | stopped
    now: bool = False  # Send now: interrupt what's going on for it (app/interrupt.py)
    now_at: datetime | None = None  # when Send now was pressed, maybe long after it was sent
    step: int | None = None  # the next action it was picked up before, if any
    created_at: datetime = Field(default_factory=_now)
    settled_at: datetime | None = None


class User(SQLModel, table=True):
    """A person who can sign in to the web UI. (Agents and workers never sign in.)"""

    id: str = Field(default_factory=_id, primary_key=True)
    username: str = Field(index=True, sa_column_kwargs={"unique": True})
    password_hash: str
    # TOTP two-factor: base32 secret once confirmed; pending_totp holds one being set up.
    totp_secret: str | None = None
    pending_totp: str | None = None
    is_admin: bool = True
    created_at: datetime = Field(default_factory=_now)
    password_changed_at: datetime = Field(default_factory=_now)
    last_login_at: datetime | None = None


class AuthSession(SQLModel, table=True):
    """A signed-in browser. The cookie holds a random token; only its hash is stored."""

    id: str = Field(default_factory=_id, primary_key=True)
    token_hash: str = Field(index=True, sa_column_kwargs={"unique": True})
    user_id: str = Field(foreign_key="user.id", index=True)
    created_at: datetime = Field(default_factory=_now)
    last_seen_at: datetime = Field(default_factory=_now)
    expires_at: datetime
    ip: str = ""
    user_agent: str = ""


class ApiToken(SQLModel, table=True):
    """A personal API token for scripts (Authorization: Bearer ahq_...). Hash only."""

    id: str = Field(default_factory=_id, primary_key=True)
    user_id: str = Field(foreign_key="user.id", index=True)
    name: str
    prefix: str = Field(index=True)  # the visible part, e.g. ahq_3f9a1c2b, to tell tokens apart
    token_hash: str = Field(sa_column_kwargs={"unique": True})
    created_at: datetime = Field(default_factory=_now)
    last_used_at: datetime | None = None
    expires_at: datetime | None = None


class AuthEvent(SQLModel, table=True):
    """Sign-in audit log: logins, failures, lockouts, password/2FA/token changes."""

    id: str = Field(default_factory=_id, primary_key=True)
    at: datetime = Field(default_factory=_now, index=True)
    kind: str = Field(index=True)
    username: str = ""
    ip: str = ""
    user_agent: str = ""
    detail: str = ""


class SystemSetting(SQLModel, table=True):
    """Small key/value store for settings edited in the UI (e.g. memory settings)."""

    key: str = Field(primary_key=True)
    value: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class SubagentRequest(SQLModel, table=True):
    """An agent asking you for sub-agents (like an FTE request): what, why, how much."""

    id: str = Field(default_factory=_id, primary_key=True)
    agent_id: str = Field(foreign_key="agentdef.id", index=True)
    thread_id: str = Field(foreign_key="thread.id", index=True)
    job_id: str | None = None
    why: str = Field(default="", sa_column=Column(Text, default=""))
    why_not_existing_agents: str = Field(default="", sa_column=Column(Text, default=""))
    # [{role, purpose, model, provider_id, tools, est_minutes}]
    subagents: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    hours: float = 4  # how long the agent wants the grant for
    # The system's own estimate of the cost: models, sizes, where they run, ledger averages.
    estimate: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    # pending | approved | denied | expired
    status: str = Field(default="pending", index=True)
    # What you approved: {count, concurrent, max_minutes, max_requests, models, tool_server_ids}
    grant: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    used: int = 0
    note: str = Field(default="", sa_column=Column(Text, default=""))  # your note to the agent
    message_id: str | None = None
    expires_at: datetime | None = None  # grant end (approved) or when an unanswered request lapses
    decided_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)


class UsageRecord(SQLModel, table=True):
    """The ledger: one row per agent run (a turn, a delegated task or a sub-agent task)."""

    id: str = Field(default_factory=_id, primary_key=True)
    at: datetime = Field(default_factory=_now, index=True)
    agent_id: str = Field(index=True)
    agent_name: str = ""
    is_subagent: bool = False
    parent_agent_id: str | None = None   # for sub-agents: the agent that created them
    job_id: str | None = None
    thread_id: str | None = None
    provider_id: str | None = None
    provider_name: str = ""
    model: str = ""
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0
    ok: bool = True


class SpendBudget(SQLModel, table=True):
    """A budget on the ledger (Reports → Budgets; app/budgets.py): warn when an agent or a
    provider gets near a limit you set for a day, week or month. It only ever warns; nothing
    is stopped or switched to another model."""

    id: str = Field(default_factory=_id, primary_key=True)
    scope: str = Field(default="agent", index=True)   # agent | provider
    target_id: str = Field(index=True)                # an AgentDef.id or a ModelProvider.id
    period: str = "day"                               # day | week | month (your time zone)
    # requests | tokens | local_minutes (run time on your own hardware) | cost_usd (API providers)
    metric: str = "requests"
    limit: float = 0
    warn_pct: int = 80        # the early warning; another one goes out at 100%
    enabled: bool = True
    note: str = Field(default="", sa_column=Column(Text, default=""))
    # Warnings already sent: {"period": "2026-11-24", "levels": [80, 100]}
    state: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now)


class MemoryKind(str, Enum):
    fact = "fact"              # something true about the environment
    incident = "incident"      # something that happened and how it was handled
    preference = "preference"  # how the user wants things done
    procedure = "procedure"    # how to do something
    note = "note"


class MemoryScope(str, Enum):
    team = "team"      # visible to every agent
    agent = "agent"    # visible only to one agent
    thread = "thread"  # visible only within one conversation


class Memory(SQLModel, table=True):
    """Long-term memory. Never silently overwritten: outdated memories are retired
    (invalidated_at) and optionally point at the memory that replaced them."""

    id: str = Field(default_factory=_id, primary_key=True)
    text: str = Field(sa_column=Column(Text, nullable=False))
    kind: MemoryKind = MemoryKind.fact
    scope: MemoryScope = MemoryScope.team
    agent_id: str | None = Field(default=None, index=True)
    thread_id: str | None = Field(default=None, index=True)
    # auto:delegation, auto:event, agent, user, tidy
    source: str = "user"
    source_job_id: str | None = None
    created_by: str | None = None  # agent ID, or None for you
    valid_from: datetime = Field(default_factory=_now)
    invalidated_at: datetime | None = Field(default=None, index=True)
    invalidated_reason: str | None = None
    superseded_by: str | None = None
    last_confirmed: datetime = Field(default_factory=_now)
    times_seen: int = 1
    # Embedding (portable copy; on Postgres with pgvector the vector column is used instead).
    embedding: list[float] | None = Field(default=None, sa_column=Column(JSON))
    embedding_model: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class Subscription(SQLModel, table=True):
    """Wakes an agent when a matching MQTT message arrives."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, unique=True)
    # MQTT topic filter; + and # wildcards allowed, e.g. homelab/alerts/#
    topic_filter: str
    agent_id: str = Field(foreign_key="agentdef.id")
    # Conversation the events go to. Empty = a dedicated thread is created on first event.
    thread_id: str | None = None
    # {topic} and {payload} are filled in. Empty = the default prompt.
    prompt_template: str = Field(default="", sa_column=Column(Text, default=""))
    # Ignore further matches for this long after one fires (alert-storm protection).
    min_interval_seconds: int = 60
    # Turns an MQTT message starts here (and work they delegate) ask before using any tool that
    # isn't marked read-only, even where your approval rules say allow. Webhook events follow
    # their webhook's own setting instead (WebhookEndpoint.cautious).
    cautious: bool = True
    enabled: bool = True
    created_at: datetime = Field(default_factory=_now)


class WebhookEndpoint(SQLModel, table=True):
    """An inbound webhook: POST /hooks/<name> turns a delivery into the event
    webhook/<source>/<event>, which Events subscriptions route to agents like MQTT."""

    id: str = Field(default_factory=_id, primary_key=True)
    # URL path part, lowercase letters, digits and dashes, e.g. gitea -> /hooks/gitea
    name: str = Field(index=True, unique=True)
    # Second topic level; empty = the name.
    source: str = ""
    # How the sender proves itself: "gitea" (X-Gitea-Signature, HMAC-SHA256 of the body
    # with the secret) or "token" (the secret in X-Webhook-Token, a Bearer header or ?token=).
    auth_mode: str = "token"
    # Kept readable because HMAC checks need it; shown once when created or rotated.
    secret: str = ""
    # Where the event name (last topic level) comes from: this header, else this dotted
    # JSON field, else "event". Empty header = the preset's (X-Gitea-Event for gitea).
    event_header: str = ""
    event_field: str = ""
    # Header carrying the sender's delivery ID, for the duplicate check. Empty = the
    # preset's (X-Gitea-Delivery for gitea); token hooks without one aren't checked.
    delivery_header: str = ""
    # Comma-separated CIDRs the sender must come from; empty = AHQ_WEBHOOK_NETWORKS (your LAN).
    allowed_networks: str = ""
    # Requests per minute before 429; 0 = no limit.
    rate_per_minute: int = 60
    # Turns this hook starts (and work they delegate) ask before using any tool that isn't
    # marked read-only, even where your approval rules say allow.
    cautious: bool = True
    enabled: bool = True
    created_at: datetime = Field(default_factory=_now)
    last_delivery_at: datetime | None = None


class WebhookDelivery(SQLModel, table=True):
    """One request to a webhook, for the delivery log on the Events page. Accepted,
    duplicate and cooldown rows keep the body; rejected and too-large ones only metadata.
    The newest AHQ_WEBHOOK_KEEP_DELIVERIES per hook are kept."""

    id: str = Field(default_factory=_id, primary_key=True)
    hook_id: str = Field(index=True)
    at: datetime = Field(default_factory=_now, index=True)
    # accepted | no_match | cooldown | duplicate | rejected | too_large | blocked | rate_limited
    status: str = Field(index=True)
    topic: str = ""
    event: str = ""
    ip: str = ""
    delivery_id: str = ""  # the sender's, e.g. X-Gitea-Delivery
    # Request headers without secrets (Authorization, tokens, signatures, cookies).
    headers: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON))
    body: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    body_bytes: int = 0
    # One per matching subscription: result (queued/cooldown), job, thread, missing fields, prompt.
    outcomes: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    test: bool = False  # sent from the Events page
    replay_of: str | None = None
    detail: str = ""


class WorkStatus(str, Enum):
    """Where a work item is on the board."""

    backlog = "backlog"          # captured, not yet agreed to (you move it to Ready)
    ready = "ready"              # agreed; the agent pulls it when it has a free WIP slot
    in_progress = "in_progress"  # being worked (goals: the runner keeps it moving)
    waiting = "waiting"          # waiting on something: a delegate, an approval, you, a time
    review = "review"            # the agent says it's done; waiting for you to confirm
    blocked = "blocked"          # stopped by a guard (limits, no progress) or by you
    done = "done"
    dropped = "dropped"


class WorkItem(SQLModel, table=True):
    """Something an agent is working toward, kept outside its context window.

    A *goal* is an outcome with a definition of done (a GTD project); its *actions* are
    the next actions that get there (child rows). Later kinds, such as incidents, use
    the same row: the fields below are not specific to goals.
    """

    id: str = Field(default_factory=_id, primary_key=True)
    kind: str = Field(default="goal", index=True)   # goal | action (incident later)
    parent_id: str | None = Field(default=None, index=True)
    owner_agent_id: str | None = Field(default=None, foreign_key="agentdef.id", index=True)
    title: str
    # What it's for and how to tell it's finished. Locked for the agent once work starts;
    # only you change them.
    objective: str = Field(default="", sa_column=Column(Text, default=""))
    done_criteria: str = Field(default="", sa_column=Column(Text, default=""))
    status: WorkStatus = Field(default=WorkStatus.backlog, index=True)
    # Why it's waiting or blocked: {"kind": "delegation"|"approval"|"handoff"|"user"|"time"|
    # "limit"|"stalled"|"stopped", "detail": ..., "until": iso time, "job_ids": [...]}
    waiting_on: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON))
    priority: int = 0        # higher first
    position: float = 0      # order within a column (lower first)
    # Goals: the conversation their turns run in.
    thread_id: str | None = Field(default=None, foreign_key="thread.id", index=True)
    # Where it came from: {"kind": "user"|"agent"|"schedule"|"event", ...}
    source: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    # Agent-proposed goals wait for your OK (Requests) before they can leave the backlog.
    proposed: bool = Field(default=False, index=True)
    proposal_reason: str = Field(default="", sa_column=Column(Text, default=""))
    # Groups related events into one item (incidents); unused by goals.
    correlation_key: str | None = Field(default=None, index=True)
    # Goals: {"max_turns", "max_hours", "max_requests", "stall_turns"}; empty = defaults.
    limits: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    turns: int = 0               # goal turns run so far
    stalled_turns: int = 0       # goal turns in a row that changed nothing on the board
    revision: int = 0            # bumped on every change that counts as progress
    last_job_id: str | None = None   # the goal turn the runner queued most recently
    # Actions: who's working it (None = the goal's own agent; else a sub-agent on its team),
    # that sub-agent's job, and the actions that must be done before this one can start.
    assignee_agent_id: str | None = Field(default=None, index=True)
    job_id: str | None = None
    depends_on: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    turn_revision: int = 0           # `revision` when that turn was queued (for stall checks)
    # The agent's claim that it's done, with evidence (goals), or an action's result.
    result: str = Field(default="", sa_column=Column(Text, default=""))
    review_note: str = Field(default="", sa_column=Column(Text, default=""))  # your note on a review
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None


class WorkItemEvent(SQLModel, table=True):
    """The log of a work item: every state change, note, action result and claim. This is
    the agent's external memory of what it has tried."""

    id: str = Field(default_factory=_id, primary_key=True)
    item_id: str = Field(index=True)            # the goal (actions log under their goal)
    action_id: str | None = None                # the action it is about, if any
    at: datetime = Field(default_factory=_now, index=True)
    actor: str = ""                             # "you", "runner", or the agent's name
    kind: str = ""                              # created, status, action_added, note, ...
    text: str = Field(default="", sa_column=Column(Text, default=""))
    data: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class NotificationChannel(SQLModel, table=True):
    """Somewhere your notifications go: MQTT, a Telegram bot or a Discord bot (see
    app/notifications.py). Chat channels also take your answers: buttons decide requests,
    replies continue conversations, and other messages go to the channel's default agent."""

    id: str = Field(default_factory=_id, primary_key=True)
    name: str = Field(index=True, unique=True)
    kind: str = "telegram"  # mqtt | telegram | discord
    # Kind-specific settings. Telegram: {"token" (sealed), "bot_username"}. Discord: {"token"
    # (sealed), "bot_username", "bot_id", "application_id", "message_content"}. MQTT: {"topic"}.
    # Secrets are encrypted at rest when AHQ_SECRET_KEY is set (see webhooks.seal).
    config: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    # Off: requests arrive with a link only, and buttons and approve/deny replies are refused.
    decisions_allowed: bool = True
    # Messages that aren't a reply to a notice go to this agent, in the channel's own chat.
    default_agent_id: str | None = None
    chat_thread_id: str | None = None
    # The people allowed to use it, paired with a code from the UI, and where their notices
    # go: [{"user_id", "chat_id", "name", "paired_at"}]. Anyone else is ignored.
    paired: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    # Topics given to agents (Telegram forum topics): a message in one goes to that agent, in
    # a conversation of the topic's own, and that agent's notices go there too.
    # [{"chat_id", "topic_id", "agent_id", "thread_id", "name"}]
    topics: list[dict[str, Any]] | None = Field(default_factory=list, sa_column=Column(JSON))
    pairing_code: str | None = None
    pairing_expires_at: datetime | None = None
    enabled: bool = True
    last_error: str = ""
    last_ok_at: datetime | None = None
    created_at: datetime = Field(default_factory=_now)


class NotificationRoute(SQLModel, table=True):
    """Which notices a channel gets. A channel gets a notice when any of its rules match."""

    id: str = Field(default_factory=_id, primary_key=True)
    channel_id: str = Field(index=True)
    types: list[str] = Field(default_factory=list, sa_column=Column(JSON))      # empty = every type
    agent_ids: list[str] = Field(default_factory=list, sa_column=Column(JSON))  # empty = every agent
    # Alerts below this severity (info < warning < critical) don't match this rule.
    min_severity: str = "info"
    enabled: bool = True
    created_at: datetime = Field(default_factory=_now)


class Notice(SQLModel, table=True):
    """One notification: a request for you, an alert or an agent's reply, sent to the
    channels whose rules match. `ref` is what it is about, so a decision made anywhere
    settles it everywhere."""

    id: str = Field(default_factory=_id, primary_key=True)
    type: str = Field(index=True)
    ref_kind: str = ""          # tool_approval, subagent_request, goal, ... ("" = none)
    ref_id: str = Field(default="", index=True)
    thread_id: str | None = None
    message_id: str = ""        # an agent's answer: the message in the chat it came from
    agent_name: str = ""
    title: str = ""
    body: str = Field(default="", sa_column=Column(Text, default=""))
    link: str = ""
    # Buttons: [{"id", "label"}]. Empty = nothing to decide (a reply still goes to the thread).
    actions: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    severity: str = ""
    event: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    status: str = "open"        # open | settled
    outcome: str = ""           # e.g. "Approved via Telegram (Alex)"
    created_at: datetime = Field(default_factory=_now, index=True)
    settled_at: datetime | None = None


class NoticeDelivery(SQLModel, table=True):
    """A notice sent to one chat of one channel: the message to edit when it's settled,
    and what a reply to that message is about."""

    id: str = Field(default_factory=_id, primary_key=True)
    notice_id: str = Field(index=True)
    channel_id: str = Field(index=True)
    chat_id: str = ""
    message_id: str = Field(default="", index=True)
    status: str = "sent"        # sent | failed | part (an earlier part of a split answer)
    error: str = ""
    at: datetime = Field(default_factory=_now, index=True)


class ChannelInbound(SQLModel, table=True):
    """What came in on a chat channel: decisions, replies, chats, pairings and refusals."""

    id: str = Field(default_factory=_id, primary_key=True)
    channel_id: str = Field(index=True)
    at: datetime = Field(default_factory=_now, index=True)
    # decision | reply | steer | chat | pairing | refused | ignored
    kind: str = Field(index=True)
    sender_id: str = ""
    sender_name: str = ""
    notice_id: str | None = None
    thread_id: str | None = None
    detail: str = Field(default="", sa_column=Column(Text, default=""))


# --------------------------------------------------------------------------- the sentry
# Append-only records the sentry reads (app/audit.py writes them), and the sentry's own
# tables (app/sentry/). See docs/sentry.md.


class ConfigChange(SQLModel, table=True):
    """Who changed what in Agent HQ's configuration: agents, tool servers (approval rules),
    providers, skills, events, webhooks, channels and the sentry's own settings. Written
    automatically on every database flush (app/audit.py); values are not stored, only
    which fields changed."""

    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=_now, index=True)
    actor_kind: str = Field(default="system", index=True)  # user | agent | system
    actor_id: str = ""
    actor_name: str = ""
    via: str = ""            # session | token (a user); job (an agent); "" (system)
    job_id: str | None = None
    target_kind: str = Field(index=True)   # agent | tool_server | provider | skill | sentry | ...
    target_id: str = ""
    target_name: str = ""
    action: str = "update"   # create | update | delete
    fields: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    # Facts about the target at the time, for rules: e.g. {"is_subagent": true}.
    meta: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))


class ToolCallLog(SQLModel, table=True):
    """Every call an agent made, or tried to make, to a tool server, with the approval
    decision (app/audit.py). Arguments are masked (app/redact.py) and cut short."""

    id: int | None = Field(default=None, primary_key=True)
    at: datetime = Field(default_factory=_now, index=True)
    agent_id: str = Field(default="", index=True)
    agent_name: str = ""
    job_id: str | None = None
    thread_id: str | None = Field(default=None, index=True)
    server_id: str = ""
    server_name: str = ""
    tool: str = ""
    mode: str = "allow"         # allow | ask | block, as decided for this call
    # Where the mode came from: rule (yours, for this tool), server (your "*" rule),
    # suggested (the server's own metadata), default (nothing set: allow).
    mode_source: str = "default"
    read_only: bool = False
    destructive: bool | None = None
    # ran | error | blocked | denied | expired (asked: approved calls are "ran")
    outcome: str = "ran"
    asked: bool = False
    cautious: bool = False      # started by a webhook or MQTT message
    args: str = Field(default="", sa_column=Column(Text, default=""))


class SentrySetting(SQLModel, table=True):
    """The sentry's settings (one row), changed only from your signed-in browser with your
    password or 2FA code. The sentry reads it; Agent HQ never acts on it."""

    id: int = Field(default=1, primary_key=True)
    enabled: bool = True
    # {"R1": {"enabled": true, "severity": "critical"}, ...}; missing = the rule's default.
    rules: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    # {"reroute_window_minutes": 15, "cooldown_minutes": 15, "repeat_critical_minutes": 15}
    thresholds: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    version: int = 0
    updated_at: datetime = Field(default_factory=_now)
    updated_by: str = ""


class SentryFinding(SQLModel, table=True):
    """Something a sentry rule caught. Written only by the sentry; you acknowledge it or
    mark it a false positive on Reports → Sentry. `sig` is the sentry's HMAC over the
    finding, so it can tell if one was changed or deleted behind its back."""

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=_now, index=True)
    last_seen_at: datetime = Field(default_factory=_now)
    rule: str = Field(index=True)
    severity: str = Field(index=True)   # critical | high | medium | low
    title: str = ""
    detail: str = Field(default="", sa_column=Column(Text, default=""))
    agent_id: str | None = Field(default=None, index=True)
    agent_name: str = ""
    job_id: str | None = None
    thread_id: str | None = None
    # Same rule, agent and subject within the cooldown: counted on the open finding.
    dedupe_key: str = Field(default="", index=True)
    count: int = 1
    evidence: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON))
    # open | acknowledged | false_positive
    status: str = Field(default="open", index=True)
    acknowledged_at: datetime | None = None
    acknowledged_by: str = ""
    note: str = ""
    alerted_at: datetime | None = None
    alerts: int = 0
    sig: str = ""


class SentryState(SQLModel, table=True):
    """The sentry's own bookkeeping: read positions, the expected number of findings."""

    key: str = Field(primary_key=True)
    value: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON))
    updated_at: datetime = Field(default_factory=_now)
