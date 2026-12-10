# Sentry

The sentry watches what the agents do and reports to you alone. It is a detective control: it
doesn't block anything (approvals, network placement and tool-server tokens do that). It makes
sure you hear quickly, from something no agent can influence, when a control is bypassed or
misconfigured. Back to the [overview](../README.md).

It isn't an agent. It runs as its own service (`sentry` in `docker-compose.yml`, `python -m
app.sentry`), reads Agent HQ's records with a read-only database role, applies plain rules
written as code, and alerts you on a Telegram bot of its own. No agent can see it, call it,
delegate to it, @mention it or change it.

```mermaid
flowchart LR
    subgraph hq["Agent HQ"]
        API["hq + workers"]
        TS["tool servers"]
    end
    PG[("Postgres")]
    VOL[/"sentry-reports volume"/]
    subgraph sentry["sentry (its own network)"]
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
| R6 Changing tool with no rule | high | A tool that isn't marked read-only ran on Allow only because neither you nor the server set a mode for it (once a day per tool). Set Ask, Allow or Block for it under **Settings → Tools → Approvals**. |

Each finding carries the agent, the job and the conversation where it has them, a detail line
and the evidence (the calls or changes that matched). The same rule and subject within
`cooldown_minutes` (15) is counted on the open finding instead of raising a new one.

**Severity decides the alert.** Critical and high findings go to Telegram at once; critical ones
repeat every `repeat_critical_minutes` (15) until you acknowledge them. Medium and low findings
are kept on **Reports → Sentry** (hourly and daily digests are planned for phase 2).

## Reports → Sentry

The findings list (open by default, filter by status and severity), with the detail, the
evidence, a link to the conversation, and **Acknowledge**, **False positive** and **Reopen**.
The cards show open findings by severity and when the sentry last reported in.

**Settings** turn the sentry on or off, turn rules on or off, set each rule's severity and the
thresholds. Saving needs your password, or your 2FA code if you use 2FA. R2 can't be turned
off. The sentry tells you on Telegram whenever its settings change, and while it's off it still
watches its own settings and findings.

The page and its API (`/api/sentry/...`) answer only your signed-in browser: API tokens get
`403`, so a script, or anything that got hold of a token, can't read the findings or quiet the
sentry.

## Separation of duty

| Control | What enforces it |
|---|---|
| Its own process | The `sentry` service: not a worker, not loaded by the runtime, same image as `hq` with its own command |
| Read-only access | The `ahq_sentry` Postgres role (`deploy/sentry/roles.sql`): `SELECT` on the two logs and on only the columns its rules need (never a credential column), `SELECT` on its settings, and write access to its own two tables only |
| Its own secrets | Database URL, bot token and signing key in `deploy/sentry/sentry.env`, not in `.env`, so nothing in Agent HQ holds them |
| Not reachable by agents | Its own `sentry` network; it joins no network an agent's container is on. Only `/healthz` and `/metrics` are served |
| Invisible to agents | No tool, roster entry or knowledge collection exposes it; its API refuses API tokens |
| Its own channel | Its own Telegram bot, called directly, not through Agent HQ's notification channels. Only button presses from your chat are acted on |
| Tamper evidence | Each finding is signed with `AHQ_SENTRY_KEY` (HMAC), and so is its count; every 5 minutes it checks that none was changed or deleted (R2). Acknowledging isn't a change it flags |
| Heartbeat | `/healthz` (503 when it hasn't read the database for 2 minutes) and `/metrics` for something outside Agent HQ to watch |

Limits worth knowing: it runs on the same host as everything else, so someone with root there
could stop it (the heartbeat makes that visible, but can't prevent it). Agent HQ's own database
account owns the tables, so it could change the findings; the signatures make that visible.

## Setting it up

1. **Deploy this version.** Agent HQ creates the new tables on startup. The `sentry` service
   starts too and waits, answering `503` on `/healthz`, until you finish here.

2. **Create its database role.** Run `deploy/sentry/roles.sql` once, as the database's owner,
   with a password of your choice. With the Postgres from `deploy/infra`, on the host that runs it
   (it prints nothing on success):

   ```bash
   cd deploy/infra
   PW=$(openssl rand -hex 24); echo "$PW"
   docker compose exec -T postgres psql -U agent_hq -d agent_hq \
     -v sentry_password="'$PW'" < ../sentry/roles.sql
   ```

   With a Postgres of your own, run it with `psql` against Agent HQ's database the same way
   (`-v sentry_password="'<password>'" -f deploy/sentry/roles.sql`), as the user that owns
   Agent HQ's tables.

3. **Make a Telegram bot for it** with [@BotFather](https://t.me/BotFather) (`/newbot`). Use a new
   bot, not Agent HQ's: the point is a channel Agent HQ can't touch. Send the new bot any message.

4. **Fill in `deploy/sentry/sentry.env`** on the host that runs Agent HQ's compose stack (copy
   `sentry.env.example`; it's git-ignored):

   ```bash
   AHQ_SENTRY_DB_URL=postgresql://ahq_sentry:<password from step 2>@<database host>:5432/agent_hq
   AHQ_SENTRY_TELEGRAM_TOKEN=<the bot's token>
   AHQ_SENTRY_TELEGRAM_CHAT=          # step 5
   AHQ_SENTRY_KEY=<openssl rand -hex 32>
   AHQ_SENTRY_LINK=https://agent-hq.example.lan   # your Agent HQ address, for links in alerts
   ```

5. **Find your chat ID** and put it in `AHQ_SENTRY_TELEGRAM_CHAT`:

   ```bash
   docker compose run --rm --no-deps sentry python -m app.sentry chats
   ```

6. **Start it and check it:**

   ```bash
   docker compose up -d sentry
   docker compose exec sentry python -m app.sentry check        # what it can read
   docker compose exec sentry python -m app.sentry test-alert   # a test message on Telegram
   curl -s http://localhost:9810/healthz
   ```

   You get "Sentry started" on Telegram, and the Sentry tab shows when it last reported in.

7. **Tool server reports (R1).** `web-reader` and `mqtt-publisher` already write to the
   `sentry-reports` volume. If you run lab tools from your own overlay rather than
   `deploy/lab/compose.example.yml`, give each instance the volume and the variable as the
   example does:

   ```yaml
   volumes: ["sentry-reports:/var/log/agent-hq-sentry"]
   environment:
     SENTRY_REPORT_DIR: /var/log/agent-hq-sentry
   ```

   Package servers (`mcp-runner`) check their token in mcp-proxy and don't report refused calls.

8. **Watch the heartbeat** from outside Agent HQ (it's published on port 9810; set
   `AHQ_SENTRY_HTTP_BIND=127.0.0.1:9810` in `.env` to keep it local):

   - **Prometheus:** scrape `http://<agent-hq-host>:9810/metrics` and alert on
     `up{job="agent-hq-sentry"} == 0 or sentry_up == 0 or time() - sentry_last_poll_timestamp_seconds > 300`.
     `sentry_findings_open{severity="critical"} > 0` is worth a second alert.
   - **Zabbix:** an HTTP agent item on `http://<agent-hq-host>:9810/healthz` (required status code 200),
     with a trigger on `nodata(5m)` or a non-200 status.

## Settings in sentry.env

| Variable | Default | |
|---|---|---|
| `AHQ_SENTRY_DB_URL` | (required) | The `ahq_sentry` role's connection URL |
| `AHQ_SENTRY_TELEGRAM_TOKEN`, `AHQ_SENTRY_TELEGRAM_CHAT` | | Its bot and your chat. Without them findings are kept but you aren't alerted |
| `AHQ_SENTRY_KEY` | | Signs findings so changes to them show up (R2). Keep it out of `.env` |
| `AHQ_SENTRY_LINK` | `AHQ_PUBLIC_URL` | Agent HQ's address as you open it in a browser, for links in alerts |
| `AHQ_SENTRY_POLL_SECONDS` | 10 | How often it reads |
| `AHQ_SENTRY_KEEP_DAYS` | 180 | Acknowledged findings older than this are deleted |
| `AHQ_SENTRY_HTTP_PORT` | 9810 | `/healthz` and `/metrics` |

In Agent HQ's `.env`: `AHQ_AUDIT_KEEP_DAYS` (90) for the two logs, `AHQ_AUDIT_TOOL_CALLS=0` to stop
logging tool calls (the sentry then can't run R3 or R6), and `AHQ_SENTRY_HTTP_BIND`.

## Secrets in traces

Tool arguments and results end up in saved traces (for evals), approval requests, the tool call
log and Phoenix spans, and an agent that signs in on a desktop or reads a config file can put a
password there. Before any of them is stored or exported, `app/redact.py` masks values under
secret-looking keys (password, token, secret, api_key, authorization, cookie, credential,
session, private_key, client_secret...) at any depth, also inside JSON text, and well-known
token shapes anywhere in text (`Bearer ...`, `sk-...`, `ghp_...`, `xox?-...`, AWS key IDs,
`ahq_...`, JSON Web Tokens). It errs on the side of masking. `AHQ_TRACE_REDACT=0` turns it off.

## Troubleshooting

- **`/healthz` says 503 with "not set up".** `AHQ_SENTRY_DB_URL` is missing from
  `deploy/sentry/sentry.env`.
- **"permission denied for table ..."** in its log. Run `roles.sql` again after an upgrade that
  added what the sentry reads.
- **No alerts.** `python -m app.sentry test-alert`; check the chat ID, and that you messaged the bot.
- **An R2 right after you changed the settings in the database by hand.** That's it working:
  change them on the Sentry tab instead.
