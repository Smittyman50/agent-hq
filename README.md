# Agent HQ

A self-hosted multi-agent system. You add model providers (your Ollama servers, OpenAI, Anthropic, any OpenAI-compatible server, your ChatGPT Plus/Pro plan, or your SuperGrok plan) and create agents in the web UI, giving each one instructions, a provider and one of its models, tools, delegation rights and a **worker pool** that decides which machines run it. Supervisors delegate to other agents; delegated work always reports back to the conversation it came from. Standing goals on a Kanban board keep agents working an outcome, one next action at a time, until it's done. Jobs survive crashes and restarts, and MQTT events from your homelab can wake agents on their own. Requests and alerts reach your phone on Telegram or Discord, where you can decide them, answer agents and chat with them. Bring several agents into one chat with @mentions (a huddle) and they answer in turn, each seeing what the others said.

- **Backend:** FastAPI, LangGraph (conversation graph + checkpointing), PydanticAI (agents, typed results, MCP tools)
- **Frontend:** Angular 22 (signals, standalone components)
- **Shared infrastructure:**
  - **Postgres:** the source of truth: agents, jobs, transcripts and LangGraph checkpoints.
  - **Valkey** (or Redis): job delivery through Streams, plus results, locks, live UI events and the worker registry.
  - **MQTT:** incoming events from monitors, devices, Zabbix, Home Assistant and so on.
- **Tools:** any MCP server, registered in the UI
- **Desktops:** one `linuxserver/webtop` container each, created from the UI and dedicated to an agent or shared, driven by a small MCP server and viewable in the UI

Nothing about specific agents or models is in the code. Providers, names, roles, instructions, models, tools, pools, delegation rights and event subscriptions are all database rows, so renaming or re-tasking an agent takes effect on its next job.

**Agents get better with use, under your control:**
- **Skills:** written-down procedures agents follow, propose and improve, in the Agent Skills (SKILL.md) format so you can import others' and export your own.
- **The learning loop:** your 👍/👎 and corrections, and agents looking back at their work.
- **Your profile:** what every agent always knows about you.
- **A knowledge library:** your documents, runbooks, Obsidian vault and NAS shares, searchable with citations.
- **Evals:** they show whether a change actually helps before it's applied.

What they learn waits for your approval unless you say otherwise.

## How it works

```mermaid
flowchart LR
    subgraph clients["You and your lab"]
        UI["Angular UI<br/>(browser)"]
        SRC["Monitors, Zabbix,<br/>Home Assistant, scripts"]
    end

    subgraph hq["API process (one)"]
        API["FastAPI<br/>REST + WebSocket"]
        BR["MQTT bridge"]
    end

    subgraph infra["Shared infrastructure"]
        PG[("Postgres<br/>agents, jobs, transcripts,<br/>LangGraph checkpoints")]
        VK[("Valkey<br/>job streams per pool,<br/>results, locks, live events")]
        MQ{{"MQTT broker<br/>(Mosquitto)"}}
    end

    subgraph workers["Workers (any number, any machine)"]
        W1["worker<br/>pool: default"]
        W2["worker<br/>pool: gpu"]
        W3["worker<br/>pool: desktop"]
    end

    subgraph tools["Tools"]
        MCP["MCP servers<br/>Proxmox, OPNsense, RSS…"]
        DT["Agent desktop<br/>(webtop + desktop MCP)"]
    end

    MODELS["Models<br/>Ollama · OpenAI · Anthropic"]

    UI -- "REST / WebSocket" --> API
    SRC -- publish --> MQ
    MQ -- "subscribed topics" --> BR
    API -- "read/write" --> PG
    API -- "enqueue turn jobs,<br/>subscribe to live events" --> VK
    BR -- "enqueue turn jobs" --> VK
    VK <-- "pull jobs, ack, reclaim;<br/>delegations, results, live events" --> workers
    workers -- "agents, history" --> PG
    workers --> MODELS
    workers --> MCP
    W3 --> DT
    UI -. "watch desktop (VNC)" .-> DT
```

**Every piece of work is a job.** Your messages, MQTT events, webhooks, schedules and delegations all become jobs, written to Postgres and queued on a Valkey stream for the assignee's worker pool. Workers on any machine pull jobs, run them and acknowledge them only when they finish, so a job a crashed worker leaves behind is picked up by another. Delegated work always reports back to the conversation it came from. See [Architecture](docs/architecture.md).

## What it can do

**Agents and how they work together** ([Working with agents](docs/agents.md))
- **Tools on demand:** each model request is offered the tools the agent actually uses, with the rest a `load_tools` call away, so small local models don't re-read dozens of unused tool definitions.
- **Delegation:** supervisors hand tasks to other agents, in the foreground or the background, and get structured results back, including the sources the work rests on (URL, title, displayed date), so claims can be checked without redoing the research.
- **Live replies:** the chat shows a reply while the agent writes it.
- **Huddles:** several agents in one chat, addressed with @mentions (or @huddle for everyone).
- **Next actions:** big requests are broken into steps and worked one at a time, resuming after an interruption. Every point you asked for has a step, and the reply says which weren't met or checked. Message an agent while it works and it adjusts at its next action, or right away with Send now. You can steer the agents it delegated to as well.
- **Checked replies:** before a reply goes out, its claims are compared with the agent's notes and what it read, and what doesn't match goes back once with the quote.
- **Standing goals:** a Kanban board per agent (Backlog, Ready, In progress, Done) with WIP limits. You approve proposed goals and confirm done claims. With a team, an agent works a goal's actions in parallel with other agents or sub-agents.
- **Scheduled tasks:** plain-language or cron schedules. Each run gets a chat of its own, with older ones tidied away, or they all share one.
- **Sub-agents:** off, ask or allowed per agent, with limits and a usage ledger. Agents that may not spawn can request it, and duplicates of an existing agent are refused.

**Models** ([Models](docs/models.md))
- Ollama, OpenAI, Anthropic and any OpenAI-compatible server, plus your ChatGPT or SuperGrok plan by sign-in instead of an API key.
- A model per agent, thinking on/off and a thinking level set in the UI.
- Context windows read from the server, with older turns summarised and long tool runs trimmed to fit.
- Local-first helpers: web pages read as text, vision as a tool, and a fallback model.

**Tools** ([Tools](docs/tools.md))
- Any MCP server, registered in the UI, or installed from the MCP server catalog as a package server.
- Bundled servers: a web reader (feeds, pages, SearXNG search) and an MQTT publisher, set up on **Settings → System → Tools**. Homelab tool servers for Proxmox, TrueNAS, MikroTik, Zabbix and more are in [Lab tools](docs/labtools.md).
- Tool approvals per tool: Allow, Ask me or Block, with approval cards in the chat, the Requests inbox and your phone.

**Desktops and workbenches** ([Desktops and workbenches](docs/desktops-and-workbenches.md))
- Desktops (a browser the agent drives visually) and workbenches (an agent's own Python environment, network off by default), created in the UI and dedicated or shared.
- Scripts with tools: many tool calls in one step, each still going through approvals and tracing.
- Agents try what they build and look at what they make: real key presses in terminal programs, an optional check that a program starts before it's sent, and a look at their own charts and pages.
- Take control of an agent's desktop yourself, for example to sign in to a site, then hand it back.

**Voice** ([Voice](docs/voice.md))

- Talk to agents with the microphone and hear their replies, each agent in its own voice. Set up from **Settings → Voice**; it runs on your server's CPU, and what you say isn't kept.
- **Voice mode:** a hands-free conversation in a chat. It notices when you've finished, answers from its first sentence, and stops when you talk over it. While it works it says now and then where it is, and answers "How's it going?" without stopping the work. An agent can have a faster model for it. In a huddle, say who you mean and each agent answers in its own voice.
- Add a speech server of your own, such as Qwen3-TTS, for more voices, including ones made from a recording of someone who agreed. If it has several speech models, each agent can have its own. It can also do the listening, and show your words while you talk.

**Memory and knowledge** ([Memory and knowledge](docs/memory-and-knowledge.md))
- Long-term memory with keyword and embedding search.
- Scratch pads for interim research, kept outside the context window.
- File attachments in both directions, with images through a vision tool. Agents with a model that takes video can watch videos too.
- A knowledge library: uploads, web pages, Git repos, your Obsidian vault and NAS shares, searchable with citations. Agents can propose additions for your approval.

**Learning** ([Learning](docs/learning.md))
- Skills in the Agent Skills (SKILL.md) format: written, proposed and improved by agents, importable and exportable, with upkeep for stale ones.
- The learning loop: ratings, corrections and reflections, plus your profile.
- Evals that test a change before it's applied.

**Notifications** ([Notifications](docs/notifications.md))
- Requests and alerts on Telegram, Discord and MQTT, with routing rules. Decide requests and chat with agents from your phone.

**Operations**
- Time zone, file sizes, waiting times, OCR, webhooks and more change in the UI, without a restart ([Deployment](docs/deployment.md#settings-in-the-ui-and-in-env)).
- Sign-in with 2FA, API tokens and an audit log, behind HTTPS ([Deployment](docs/deployment.md)).
- Trust boundaries: which containers can reach which, and what enforces your approvals ([Security](docs/security.md)).
- A sentry that watches what the agents do and reports to you alone, on a Telegram bot of its own: rules for calls around your approvals, agents changing agent settings, planted instructions, and tampering ([Sentry](docs/sentry.md)).
- Inbound webhooks and MQTT events wake agents ([Architecture](docs/architecture.md), [Lab alerts](docs/lab-alerts.md)).
- Reports: live activity, the usage ledger, and budgets that warn before an agent or provider runs away with GPU time, a plan's limits or an API bill ([Budgets](docs/budgets.md)).
- Tracing to Arize Phoenix or any OpenTelemetry backend ([Observability](docs/architecture.md#observability)).
- Automatic deploys on every push with a test gate ([Auto-deploy](docs/auto-deploy.md)).

## Quick start

On one Docker host, from the latest [release](CHANGELOG.md):

```bash
git clone https://github.com/Smittyman50/agent-hq.git && cd agent-hq
git checkout "$(git tag -l 'v*' --sort=-v:refname | head -n 1)"   # the latest release
cd deploy/infra && cp .env.example .env    # set the passwords
docker compose up -d                       # Postgres and Valkey (MQTT is optional)
cd ../.. && cp .env.example .env           # set AHQ_DB_URL, AHQ_REDIS_URL and AHQ_SECRET_KEY
docker compose --profile images build      # desktop and workbench images
docker compose up -d --build
```

Set up HTTPS before the last step (see [Deployment](docs/deployment.md#sign-in-and-https)). The certificates come from your own [step-ca](https://smallstep.com/docs/step-ca/). Without one, set `AHQ_HTTP_BIND=8000` in `.env` and browse to `http://<host>:8000`, on a network you trust only. The `caddy` service then keeps restarting, which is harmless, but the desktop viewers need it.

On the first visit you'll create your account with a one-time setup code that the `hq` service prints to its log. Then add a model provider under **Settings → Model providers** and create your agents, or import the example crew from `examples/agents.example.json`.

`main` is the development version: it has the newest features and fixes, but they haven't been released yet. To move to a newer release later, see [Upgrading](docs/deployment.md#upgrading).

To run it from source for development instead, see [Getting started](docs/getting-started.md).

## Documentation

| Guide | What's in it |
|---|---|
| [Getting started](docs/getting-started.md) | Running from source on one machine, the example crew |
| [Deployment](docs/deployment.md) | Docker deploy, more machines and workers, settings in the UI and in `.env`, upgrades, sign-in and HTTPS |
| [Auto-deploy](docs/auto-deploy.md) | Deploying on every push with Gitea Actions, behind the test suite |
| [Architecture](docs/architecture.md) | Jobs, workers and pools, delegation, crash recovery, stopping work, MQTT events, webhooks, observability |
| [Working with agents](docs/agents.md) | Huddles, next actions, scheduled tasks, standing goals and teams, sub-agents, deleting agents, avatars |
| [Models](docs/models.md) | Providers and plans, thinking levels, long conversations, local-first models |
| [Tools](docs/tools.md) | Adding tools, the MCP catalog, package servers, web reader, MQTT publisher, tool approvals |
| [Lab tools](docs/labtools.md) | The homelab MCP servers and how to set them up |
| [Lab alerts](docs/lab-alerts.md) | Sending alerts from your systems to agents through webhooks |
| [Desktops and workbenches](docs/desktops-and-workbenches.md) | Workbenches, scripts with tools, desktops, taking control |
| [Memory and knowledge](docs/memory-and-knowledge.md) | Long-term memory, scratch pads, attachments and videos, the knowledge library |
| [Voice](docs/voice.md) | Talking to agents, replies read aloud, voices, speed |
| [Learning](docs/learning.md) | Skills, the learning loop, your profile, evals |
| [Notifications](docs/notifications.md) | Telegram, Discord and MQTT channels |
| [Sentry](docs/sentry.md) | The independent watcher: its rules, alerts, separation of duty, setup |
| [Budgets](docs/budgets.md) | Where the work ran, estimated API cost, per-goal totals, budgets that warn |
| [Schema migrations](docs/schema-migrations.md) | How the database schema is upgraded |
| [Development](docs/development.md) | Running the tests, the code layout, making a release |
| [Changelog](CHANGELOG.md) | What changed in each release |
| [Example homelab crew](docs/examples/homelab-crew.md) | A worked example of a lab crew |

## License

Agent HQ is released under the [MIT License](LICENSE). Copyright (c) 2026 Michael J. Smith.

Icons are from [Lucide](https://lucide.dev) (ISC License).
