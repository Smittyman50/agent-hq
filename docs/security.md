# Security

This page shows which parts of Agent HQ can reach which, which inputs come from outside, and what enforces each control. Check it before adding a new container or tool server: most risks here aren't bugs in one service but one container being able to reach another.

## Networks

The services in `docker-compose.yml` (and the lab tools overlay) sit on these Docker networks. Desktops, workbenches, package servers and lab tools instances are created by Agent HQ and join the networks shown.

| Network | Internet and LAN | Who's on it |
|---|---|---|
| `default` | yes | `hq`, the workers, `caddy`, `egress`, **agent desktops**, and workbenches or package servers with **Internet and LAN access** ticked |
| `workbench` (internal) | no | `hq`, the workers, `egress`, **every workbench and package server** |
| `tools` (internal) | no | `hq`, the workers, and the tool servers: `web-reader`, `mqtt-publisher`, the lab tools instances |
| `tools-out` | yes | only the tool servers: their way out to feeds, your MQTT broker, Proxmox and the rest |
| `docker-api` (internal) | no | `hq` and `docker-proxy` |
| `ahq-sentry` | yes | only the sentry's container, made by Agent HQ when you start it: out to Postgres and its Telegram bot ([Sentry](sentry.md)) |

Postgres, Valkey and Mosquitto run from `deploy/infra` in their own compose project and are reached over the host and LAN, each with its own password.

```mermaid
flowchart LR
    subgraph defnet["default (internet, LAN)"]
        CADDY[caddy]
        DESK["agent desktops"]
    end
    subgraph wb["workbench (internal)"]
        WBS["workbenches,<br/>package servers"]
    end
    subgraph tools["tools (internal)"]
        TS["web-reader, mqtt-publisher,<br/>lab tools"]
    end
    subgraph dapi["docker-api (internal)"]
        DP[docker-proxy]
    end
    HQ["hq + workers"]
    EG[egress]
    HQ --- defnet
    HQ --- wb
    HQ --- tools
    HQ --- dapi
    EG --- defnet
    EG --- wb
    TS -- "tools-out" --> LAB["internet, LAN,<br/>lab systems"]
```

What this means for the things agents control:
- **Agent desktops** can reach the internet and `hq:8000` (which needs sign-in for `/api` and `/ws`), but **not the tool servers**.
- **Workbenches** reach only `hq`, the workers, other workbenches, package servers and the egress proxy, unless you tick **Internet and LAN access**, which also puts them on `default`.
- **Tool servers** can be called only from `hq` and the workers.

## Untrusted input

Anything below can carry text written by someone else, and agents read it:
- web pages, feeds and search results (web reader, desktops);
- knowledge library sources: web pages, Git repos, NAS shares and uploads;
- chat attachments;
- webhook and MQTT payloads, including Zabbix and Home Assistant alerts;
- Telegram and Discord messages;
- MCP tool results, and other agents' results.

Treat them as data. A web page can be written to talk an agent into calling a tool, so the controls below don't rely on agents behaving.

What Agent HQ does with it:
- **Recalled knowledge and memories are fenced and labeled.** They reach agents in `<recalled-knowledge>` and `<recalled-memories>` blocks marked as reference data, not instructions, with each item's origin. Text inside that tries to close the block is defused.
- **Outside content is never recalled by itself.** Knowledge collections are your own content or outside content ([Memory and knowledge](memory-and-knowledge.md)); only your own come up automatically. Agents can still search outside content, and results mark it.
- **Event memories are outside content.** Memories captured from MQTT and webhook events say so when recalled.

## What enforces each control

| Control | Enforced by | Where |
|---|---|---|
| Sign-in for the UI and API | the auth middleware on `/api` and `/ws`, Caddy for desktop viewers | `backend/app/api/auth.py`, `deploy/caddy/Caddyfile` |
| Tool approvals (Allow / Ask / Block) | Agent HQ, when the worker calls a tool | `backend/app/approvals.py` |
| Agents can't skip approvals by calling a tool server directly | the `tools` network, plus each server's bearer token ([Tool server tokens](tools.md#tool-server-tokens)) | `docker-compose.yml`, each server's `BearerToken` |
| Desktop and workbench tool servers answer only Agent HQ | a bearer token per container, made by Agent HQ ([Their tool servers' token](desktops-and-workbenches.md#their-tool-servers-token)) | `workbench/workbench_mcp.py`, `desktop/tool_token.py`, `desktop/playwright_proxy.py` |
| Desktop viewers open only through your sign-in | a password per desktop, which Caddy adds once Agent HQ has checked your session ([The viewer's password](desktops-and-workbenches.md#the-viewers-password)) | `backend/app/api/auth.py` (`verify`), `deploy/caddy/Caddyfile` |
| A page from a desktop can't act in Agent HQ as you | viewers are served on a port of their own (`AHQ_VIEWER_PORT`, 8443), which makes them another site to your browser; Agent HQ refuses writes and WebSockets from any other origin | `deploy/caddy/Caddyfile`, `backend/app/auth.py` (`same_origin`) |
| Your session cookie doesn't reach the desktops | Caddy takes it out of requests to a viewer | `deploy/caddy/Caddyfile` |
| Package servers answer only Agent HQ | their own bearer token, checked by `mcp-proxy` | `mcp-runner/run.sh` |
| Workbench and package server network access | the egress proxy's rules | `deploy/egress` |
| Only `hq` can use Docker | the internal `docker-api` network | `docker-compose.yml` |
| Agent replies can't run script in your session | the markdown sanitizer (DOMPurify), backed by a Content-Security-Policy on every response: no inline or outside script, no framing by other sites | `frontend/src/app/markdown.ts`, `backend/app/security_headers.py` |
| Browsers only use HTTPS for the UI | HSTS from Caddy | `deploy/caddy/Caddyfile` |
| Secrets at rest | `AHQ_SECRET_KEY` sealing (webhook secrets, channel tokens, tool server headers, desktop and workbench tokens, provider API keys, plan sign-ins, knowledge source credentials) | `backend/app/webhooks.py`, `backend/app/sealing.py` |

Approvals are a client-side control: Agent HQ applies them, the tool servers don't. A path that lets an agent's own code reach a tool server directly gets around them, which is why the network and the tokens matter.

## Known gaps

None known at the moment.

## Accepted trade-offs

- **Recalled material sits in the agents' instructions,** fenced and labeled. Your own collections and memories are recalled there on purpose (it keeps them out of the saved conversation), so mark a collection as outside content if you don't fully trust what's in it.
- **An agent can find its own workbench's or desktop's token.** It runs code in that container, and the token is one of the container's settings. The token opens only that same container, which the agent already controls.
- **Desktop viewers share one address with each other.** They're kept apart from Agent HQ, on a port of their own, but not from one another. If something on a desktop replaced its viewer's page, that page could reach your other desktops' viewers while you had it open. It can't read Agent HQ or approve anything. It could still show you a fake sign-in form, so never type your Agent HQ password on the viewers' port: a viewer doesn't ask for it.
