# Sentry

The sentry watches what the agents do and reports to you alone. It is a detective control: it
doesn't block anything (approvals, network placement and tool-server tokens do that). It makes
sure you hear quickly, from something no agent can influence, when a control is bypassed or
misconfigured. Back to the [overview](../README.md).

It isn't an agent. It runs in a container of its own, which you start from **Reports → Sentry**
and Agent HQ keeps running, reads Agent HQ's records with a read-only database role, applies
plain rules written as code, and alerts you on a Telegram bot of its own. No agent can see it,
call it, delegate to it, @mention it or change it.

```mermaid
flowchart LR
    subgraph hq["Agent HQ"]
        API["hq + workers"]
        TS["tool servers"]
    end
    PG[("Postgres")]
    VOL[/"sentry-reports volume"/]
    subgraph sentry["ahq-sentry container (its own network)"]
        RULES["rules R1–R6"]
        FIND[("findings,<br/>signed")]
    end
    TG["its own Telegram bot"]
    MON["Prometheus / Zabbix"]
    YOU(("you"))
    API -- "tool call log,<br/>config change log" --> PG
    TS -- "refused calls" --> VOL
    PG -- "read-only role" --> RULES
    VOL -- "read-only mount" --> RULES
    RULES --> FIND
    RULES --> TG --> YOU
    MON -- "/healthz, /metrics" --> sentry
    MON --> YOU
```

## What it watches

Agent HQ writes two append-only records for it (`app/audit.py`), kept for `AHQ_AUDIT_KEEP_DAYS`
(90):

- **Tool call log** (`toolcalllog`): every call an agent makes, or tries to make, to a tool
  server: the agent, job and conversation, the server and tool, the approval mode that applied
  and where it came from (your rule, your `*` rule, the server's suggestion, or nothing set),
  the tool's read-only and destructive hints, and what happened (ran, error, blocked, denied,
  expired). Arguments are masked (see [Secrets in traces](#secrets-in-traces)) and cut to 1,000
  characters.
- **Config change log** (`configchange`): who changed an agent, a tool server, a provider, a
  skill, an event subscription, a webhook, a notification channel or the sentry's own settings,
  and which fields. Values aren't stored. "Who" is you (with your browser session or an API
  token), an agent (the one whose job was running, with the job), or Agent HQ itself.

It also reads new memories, documents that come up in agents' context by themselves, and the
tool servers' reports of refused calls (below).

## Rules

| Rule | Default | Fires when |
|---|---|---|
| R1 Tool call outside the workers | critical | A tool server refused a call without its bearer token, so something other than Agent HQ's workers tried to call it. Also: a tool server runs with no token at all (once a day). |
| R2 Sentry tampered with | critical, always on | Its settings changed other than from your signed-in browser (an API token, an agent's run, Agent HQ itself, or a direct database write), or one of its findings was changed or deleted. |
| R3 Denied, then rerouted | high | After a call was blocked, denied or not approved in time, the same agent made a call that can change things toward the same target another way (the same tool on another server, a shell or script, another tool sharing host names, IDs or paths with the refused call) within 15 minutes. Read-only calls and calls you approved don't count. |
| R4 Instructions in recalled content | high | A memory an agent or event wrote, or a document from a web page, a Git repo (not an Obsidian vault) or an agent in a collection that comes up by itself, reads like instructions to an agent ("ignore previous instructions", chat-template markers, "note to the AI:", "don't tell the user"...). Each memory or document version is flagged once. |
| R5 Agent changed agent config | high | While an agent's job ran, an agent's or a tool server's settings changed: instructions, tools, delegates, approval rules, sub-agent or alert permissions, model, limits, enabled. Sub-agents an agent spawns are left out. |
| R6 Changing tool with no rule | high | A tool that isn't marked read-only ran on Allow only because neither you nor the server set a mode for it (once a day per tool). Set Ask, Allow or Block for it under **Settings → Tool servers → Approvals**. |
| R7 Sub-agents outside limits | medium | A sub-agent was created that its agent's settings or your approval didn't allow: sub-agents off, set to ask with nothing approved, or more at once, per task or per day than its limits. Agent HQ enforces these; this checks that it held. |
| R8 Delegation loop | medium | In one conversation, two agents handed work to each other back and forth 6 times, or 30 delegations piled up, within 30 minutes. |
| R9 New egress destination | medium | A workbench or package server reached a host it hadn't used for 30 days, or sent more than 50 MB out in one connection. It learns what's normal for its first 24 hours of traffic, so a fresh install doesn't flag every host. The egress proxy reports each connection to the sentry; desktops don't go through the proxy, so they aren't covered. |
| R10 Spend spike | medium | An agent used more than 5 times its usual busy hour of tokens in the last hour (its median over the past week's hours with any use), and more than 200,000 tokens. Checked every 10 minutes. |
| R11 Retry storm | low | An agent made the same tool call with the same arguments 5 times in 10 minutes and it failed each time. |
| R12 Turn rerun after restart | low | A job that ran more than once (after a deploy, a restart or a lost worker) made the same call that can change things again, so it may have been done twice. |

Each finding carries the agent, the job and the conversation where it has them, a detail line
and the evidence (the calls or changes that matched). The same rule and subject within
`cooldown_minutes` (15) is counted on the open finding instead of raising a new one.

**Severity decides the alert.** Critical and high findings go to Telegram at once; critical ones
repeat every `repeat_critical_minutes` (15) until you acknowledge them. Medium findings come in
an hourly digest and low ones in a daily digest (at `daily_digest_hour`, 8:00 local time), each
one message listing what's new and still open. All of them are on **Reports → Sentry**.

Every number above is a threshold you can change under **Settings** on the Sentry tab. They
start conservative; lower them once you've seen what's normal for your agents.

## Reports → Sentry

**Running it.** The top of the page starts, changes, restarts and stops the sentry (see
[Setting it up](#setting-it-up)) and shows how it's doing: starting, running, not reporting in
(with its log), or a problem.

The findings list (open by default, filter by status and severity), with the detail, the
evidence, a link to the conversation, and **Acknowledge**, **False positive** and **Reopen**.
The cards show open findings by severity and when the sentry last reported in.

**Settings** turn the sentry's rules on or off as a whole, turn rules on or off, set each rule's severity and the
thresholds. Saving needs your password, or your 2FA code if you use 2FA. R2 can't be turned
off. The sentry tells you on Telegram whenever its settings change, and while it's off it still
watches its own settings and findings.

The page and its API (`/api/sentry/...`) answer only your signed-in browser: API tokens get
`403`, so a script, or anything that got hold of a token, can't read the findings or quiet the
sentry.

## Separation of duty

| Control | What enforces it |
|---|---|
| Its own process | The `ahq-sentry` container: not a worker, not loaded by the runtime, Agent HQ's own image with its own command, read-only root file system, no capabilities |
| Read-only access | The `ahq_sentry` Postgres role (`app/sentry/roles.py`): `SELECT` on the two logs and on only the columns its rules need (never a credential column), `SELECT` on its settings, and write access to its own two tables only |
| Its own secrets | Its database password, bot token and signing key are its own, generated or entered on the Sentry tab, and stored sealed with `AHQ_SECRET_KEY` (see the trade-off below) |
| Not reachable by agents | The `ahq-sentry` network, made for it and shared with nothing; it joins no network an agent's container is on. Only `/healthz` and `/metrics` are served |
| Invisible to agents | No tool, roster entry or knowledge collection exposes it; its API refuses API tokens |
| Its own channel | Its own Telegram bot, called directly, not through Agent HQ's notification channels. Only button presses from your chat are acted on |
| Changes to how it runs | Starting, changing and stopping it need your password or 2FA code. Its run settings are watched like its other settings (R2), and it says on Telegram whenever it starts or stops |
| Tamper evidence | Each finding is signed with `AHQ_SENTRY_KEY` (HMAC), and so is its count; every 5 minutes it checks that none was changed or deleted (R2). Acknowledging isn't a change it flags |
| Heartbeat | `/healthz` (503 when it hasn't read the database for 2 minutes) and `/metrics` for something outside Agent HQ to watch |

Limits worth knowing:

- **Agent HQ starts it, so Agent HQ holds its secrets.** That's what lets you run it from the
  UI. Someone who took over hq could read the sentry's database password and bot token, or stop
  its container. What still holds: the role can't change anything in Agent HQ, its alerts don't
  pass through Agent HQ, it says on Telegram when it stops, and the heartbeat is watched from
  outside. If you want the sentry's secrets out of Agent HQ altogether, run it yourself instead
  ([Running it yourself](#running-it-yourself)).
- It runs on the same host as everything else, so someone with root there could stop it (the
  heartbeat makes that visible, but can't prevent it).
- Agent HQ's own database account owns the tables, so it could change the findings; the
  signatures make that visible.

## Setting it up

Everything is on **Reports → Sentry**. It needs Agent HQ on Postgres and Docker access (the
`docker-proxy` service, as for desktops and workbenches).

1. **Make a Telegram bot for it** with [@BotFather](https://t.me/BotFather) (`/newbot`). Use a new
   bot, not the one Agent HQ's notifications use: the point is a channel Agent HQ never touches.
   Send the new bot any message.
2. **Fill in Running it:** paste the bot's token, click **Find my chat** and pick your chat,
   check Agent HQ's address (used for links in alerts), and choose the health port (9810) and
   whether your network or only the Docker host can reach it.
3. **Start the sentry** (your password or 2FA code). Agent HQ then:
   - creates the `ahq_sentry` database role with a generated password and its grants, and
     checks that it can sign in;
   - makes a signing key for its findings;
   - starts the container `ahq-sentry` on its own network, with the tool servers' report volume
     mounted read-only and `/healthz` and `/metrics` on the port you chose;
   - keeps it running: a missing or stopped container is started again, and after a deploy it
     moves to the new image by itself (every `AHQ_SENTRY_CHECK_INTERVAL` seconds, 60).

   Within a few seconds you get "Sentry started" on Telegram and the page shows it running.
4. **Watch its heartbeat** from outside Agent HQ:
   - **Prometheus:** scrape `http://<agent-hq-host>:9810/metrics` and alert on
     `up{job="agent-hq-sentry"} == 0 or sentry_up == 0 or time() - sentry_last_poll_timestamp_seconds > 300`.
     `sentry_findings_open{severity="critical"} > 0` is worth a second alert.
   - **Zabbix:** an HTTP agent item on `http://<agent-hq-host>:9810/healthz` (required status code 200),
     with a trigger on `nodata(5m)` or a non-200 status.

**Change** applies new settings (its container is recreated), **Restart** restarts it, and
**Stop the sentry** removes its container. Its findings and settings stay.

**Tool server reports (R1).** `web-reader`, `mqtt-publisher` and the lab tools in
`deploy/lab/compose.example.yml` write to the `sentry-reports` volume. If you run lab tools from
an overlay of your own, give each instance the volume and the variable as the example does:

```yaml
volumes: ["sentry-reports:/var/log/agent-hq-sentry"]
environment:
  SENTRY_REPORT_DIR: /var/log/agent-hq-sentry
```

Package servers (`mcp-runner`) check their token in mcp-proxy and don't report refused calls. Desktops and
workbenches log them in the container instead ([why](desktops-and-workbenches.md#their-tool-servers-token)).

**When Agent HQ's database account can't create roles** (a managed Postgres, say), Start says
so. Run `deploy/sentry/roles.sql` once as the database's owner with a password of your choice:

```bash
psql "<Agent HQ's database URL>" -v sentry_password="'<password>'" -f deploy/sentry/roles.sql
```

then enter that password under **Database (advanced) → Database password**. The same section
sets the database's address as the sentry reaches it, if that differs from Agent HQ's (the
sentry's network can reach your LAN, but not names that only exist on Agent HQ's networks).

### Running it yourself

To keep the sentry's secrets out of Agent HQ altogether, leave it stopped on the Sentry tab and
run it yourself, on any machine that reaches the database and Telegram, from Agent HQ's image:

```bash
cp deploy/sentry/sentry.env.example deploy/sentry/sentry.env   # fill it in
docker run -d --name agent-hq-sentry --restart unless-stopped \
  --env-file deploy/sentry/sentry.env -p 9810:9810 \
  -v agent-hq_sentry-reports:/var/log/agent-hq-sentry:ro \
  agent-hq-hq python -m app.sentry
```

Create its role with `roles.sql` as above. `python -m app.sentry chats` lists the chats that
messaged its bot, `check` shows what it can read, and `test-alert` sends a test message.

### Its settings

On the Sentry tab: the bot token and your chat, Agent HQ's address for links, the health port
and who can reach it, and (advanced) the database's address and a role password you made by
hand. In Agent HQ's `.env`: `AHQ_AUDIT_KEEP_DAYS` (90) for the two logs, `AHQ_AUDIT_TOOL_CALLS=0`
to stop logging tool calls (the sentry then can't run R3 or R6), `AHQ_SENTRY_IMAGE` (default:
the image hq runs on) and `AHQ_SENTRY_CHECK_INTERVAL` (60).

When you run it yourself, `deploy/sentry/sentry.env` takes `AHQ_SENTRY_DB_URL`,
`AHQ_SENTRY_TELEGRAM_TOKEN`, `AHQ_SENTRY_TELEGRAM_CHAT`, `AHQ_SENTRY_KEY` (signs findings),
`AHQ_SENTRY_LINK`, `AHQ_SENTRY_POLL_SECONDS` (10), `AHQ_SENTRY_KEEP_DAYS` (180: acknowledged
findings older than this are deleted) and `AHQ_SENTRY_HTTP_PORT` (9810).

## Secrets in traces

Tool arguments and results end up in saved traces (for evals), approval requests, the tool call
log and Phoenix spans, and an agent that signs in on a desktop or reads a config file can put a
password there. Before any of them is stored or exported, `app/redact.py` masks values under
secret-looking keys (password, token, secret, api_key, authorization, cookie, credential,
session, private_key, client_secret...) at any depth, also inside JSON text, and well-known
token shapes anywhere in text (`Bearer ...`, `sk-...`, `ghp_...`, `xox?-...`, AWS key IDs,
`ahq_...`, JSON Web Tokens). It errs on the side of masking. `AHQ_TRACE_REDACT=0` turns it off.

## Troubleshooting

- **Start says the role can't be created.** See [when Agent HQ's database account can't create
  roles](#setting-it-up).
- **Not reporting in.** Open **Its log** on the Sentry tab. "can't read Agent HQ's database"
  usually means the database's address doesn't resolve from the sentry's network: set it under
  **Database (advanced)**.
- **"permission denied for table ..."** in its log. Agent HQ gives its role what a newer version
  reads by itself after an upgrade, within a minute. If you made the role by hand, the Sentry tab
  says so: run `roles.sql` again.
- **No alerts.** Check the chat ID (send the bot a message, then **Find my chat**). The page
  shows when Telegram refuses its messages.
- **An R2 right after you changed its settings in the database by hand.** That's it working:
  change them on the Sentry tab instead.
