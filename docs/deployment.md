# Deployment

Deploy Agent HQ with Docker: infrastructure, the application, more machines, upgrades, sign-in and HTTPS. Back to the [overview](../README.md).

## Deploy (Docker)

1. **Infrastructure,** once, on one host: `deploy/infra/docker-compose.yml` (Postgres 17 with pgvector, Valkey 8, and optionally Mosquitto 2 via the `mqtt` profile). Keeping Postgres and Valkey together on a host dedicated to Agent HQ while sharing your lab's existing MQTT broker works well: the first two hold Agent HQ's state, and MQTT is how the rest of the lab talks to it.
2. **Application:** `cp .env.example .env`, fill in the URLs and keys, set up HTTPS (next section), then `docker compose --profile images build` (the desktop and workbench images) and `docker compose up -d --build`. This starts:
   - `caddy`: HTTPS on 443 (certificate from your step-ca), with http:// redirected
   - `hq`: API, UI and MQTT bridge (plain HTTP on 8000, for this host only). Its `hq-data` volume holds the knowledge library's uploads and Git clones. NFS shares for the knowledge library are mounted here too, under `/shares` (see [Knowledge library](memory-and-knowledge.md#knowledge-library)). It also reads your step-ca root from `deploy/caddy/root_ca.crt` (`AHQ_EXTRA_CA_FILE`), so Git and web sources on your HTTPS hosts (your Gitea) are trusted.
   - `worker`: pool `default`
   - `worker-desktop`: pool `desktop`, for agents that drive desktops
   - `docker-proxy`: the Docker API `hq` uses to run desktops and workbenches, which you create under **Settings → Resources** (see [Desktops and workbenches](desktops-and-workbenches.md#desktops-and-workbenches))
   - `egress`: the workbenches' proxy, which applies each one's network rules (see [Workbenches](desktops-and-workbenches.md#workbenches-an-agents-own-python-environment))
3. **More machines:** copy `docker-compose.yml` and `.env` to another host and keep only the worker services you want there, with `--pools` set to whatever runs on that machine (`gpu`, `desktop`, `lab-east`…). Workers show up on the **Settings → System** page with their pools and load, and each pool's queue depth appears next to them.
4. **More workers on one host:** `docker compose up -d --scale worker=3`.

**Deploying on every push.** A Gitea Actions workflow can do the upgrade for you whenever `main` changes: pull, build, a `pg_dump` if schema migrations are pending, restart, health check. It runs on a Gitea runner on the server itself and does nothing until you set it up. See [docs/auto-deploy.md](auto-deploy.md).

**Worker names.** In Docker, each worker is named `<service>-<host>-<last 4 of its container ID>`, for example `worker-docker1-7090` and `worker-docker1-1c2e`. You can tell which machine and which replica it is, and scaled replicas never share a name. The host name comes from the host's `/etc/hostname`, which the compose file mounts read-only. Where that file doesn't exist (Docker Desktop), set `AHQ_HOST_NAME` in `.env`. Set `AHQ_WORKER_NAME` for a fixed name, as `worker-desktop` does, but only on a service you won't scale. A recreated container (after `up --build`) gets a new ID and so a new suffix. Its old entry drops off the System page once its heartbeat stops, and any job it left unfinished is picked up as usual.

Valkey settings that matter (already set in the infra compose file):
- `appendonly yes`: queued jobs survive a Valkey restart.
- `maxmemory-policy noeviction`: Valkey never quietly discards stream entries.
- `requirepass`: a password, which goes in `AHQ_REDIS_URL` as `redis://:password@host:6379/0`.

### Settings in the UI and in `.env`

**Settings → System** holds what you may want to adjust while Agent HQ runs, on tabs: **General** (time zone, this site's address, avatars, records, the Telegram and Discord API addresses), **Conversations** (long conversations, huddles), **Agents** (how long they wait for you, keeping on track, next actions), **Files** (sizes, scanned PDFs), **Desktops** (recreating after an update, sharing), **Tools** (the tool catalog, and the web reader's and MQTT publisher's settings) and **Webhooks and MQTT** (Agent HQ's own MQTT broker and notifications topic, webhook limits). **Find a setting** searches all of them. How long you stay signed in is on **Settings → Security**. A change is saved in the database and reaches every worker within seconds, with no restart. If the same setting is in `.env`, that's the value it starts from and goes back to when you press **Reset**.

A broker address with a password in it shows the password as dots, and is kept encrypted with `AHQ_SECRET_KEY`. Leave the dots in place to keep the password when you change the rest of the address. Changing Agent HQ's own broker reconnects within a few seconds, and emptying it turns MQTT off.

The settings on the **Tools** tab belong to the bundled tool servers, which run in containers of their own. Agent HQ sends them what you save, within a few seconds, and again whenever one restarts (see [Tool server settings](tools.md#tool-server-settings)). Each group says which registered server is using its settings.

`.env` is still needed for what Agent HQ has to know before it can read its database, or what belongs to the containers:
- the addresses and passwords of the database and Valkey, and `AHQ_SECRET_KEY`
- the site's name, certificates and ports
- worker names, pools and slots, container images and networks
- switches for one process (`AHQ_SCHEDULER`, `AHQ_GOALS`, `AHQ_CHANNELS`) and its internal timers
- tracing, and the safeguards on what is recorded (`AHQ_TRACE_REDACT`, `AHQ_AUDIT_TOOL_CALLS`)
- the tool servers' own tokens, if you fix them yourself, and the MQTT publisher's CA file (a path inside its container)

### Upgrading

Releases are Git tags named after their version, such as `v1.0.0`. `main` is the development version. **Settings → System** shows which version is running; a build of anything other than a release also names its commit, like `1.0.0+ee1f6e6`.

1. Read the [changelog](../CHANGELOG.md) for every release after yours. It says when an upgrade changes the database, and when it needs anything done by hand.
2. Get the release and build it:

   ```bash
   git fetch --tags
   git checkout v1.1.0                        # the release you're moving to
   docker compose --profile images build      # desktop, workbench, package-server and lab tools images
   docker compose build
   docker compose run --rm --no-deps hq python -m app.migrate status   # pending schema revisions
   ```
3. If any schema revisions are pending and you use Postgres, take a `pg_dump` first. SQLite databases are backed up for you.
4. `docker compose up -d`. Each process brings the database schema up to date on startup (Alembic revisions, one process at a time).

Workers on other machines need the new image too: an older one refuses to start against a database a newer version has migrated. See [Schema migrations](schema-migrations.md).

**Going back** to an older release works the same way, as long as the newer one didn't change the database. If it did, restore the backup you took first, because the older version refuses the newer schema.

### Sign-in and HTTPS

The UI and API need a sign-in. Agents and workers are unaffected, since they talk to Valkey and Postgres directly.

**Your account**
- **First run:** with no account yet, the API process logs a one-time setup code. Find it with `docker compose logs hq | grep "setup code"`. The first visit to the UI asks for it, so nobody else on your network can claim the instance before you do.
- **Passwords** are stored as Argon2id hashes and need at least 10 characters.
- **Two-factor sign-in** is optional. Turn it on under **Settings → Security** by scanning the QR code with any authenticator app.
- **Sessions** use an HttpOnly cookie that is marked Secure over HTTPS. A session ends after 7 days without use and after 30 days in any case (**Settings → Security → Sign out browsers** changes both). **Settings → Security** lists your signed-in browsers and can sign any of them out. Changing your password signs out every other browser.
- **Locked out?** `docker compose exec hq python -m app.auth set-password <username>`. The same tool can also `reset-2fa <username>`, `sign-out-all` and `unlock`.

**Protections**
- **Lockout:** 5 failed sign-ins from one address, or 10 for one username, within 15 minutes lock further attempts for 15 minutes.
- **Cross-site requests:** writes and WebSockets that use the cookie are refused when they come from another site.
- **Sign-in log:** **Settings → Security** shows sign-ins, failures, lockouts, sign-outs, and every password, 2FA, session and token change.

**API tokens** are for scripts, Home Assistant or curl. Create one under **Settings → Security**, then send `Authorization: Bearer ahq_…`. A token is shown once and stored only as a hash. It can expire, and you can revoke it. It can use the API but can't change your password, 2FA or tokens.

```bash
curl -H "Authorization: Bearer $AHQ_TOKEN" https://agent-hq.home.arpa/api/agents
```

**HTTPS with your step-ca.** The `caddy` service terminates TLS and gets its certificate from step-ca over ACME, renewing it automatically (step-ca certificates last 24 hours by default). One-time setup:
1. **On the CA,** add an ACME provisioner if you don't have one: `step ca provisioner add acme --type ACME`, then restart step-ca.
2. **Copy the root certificate** into the repo: `step ca root deploy/caddy/root_ca.crt`. It's git-ignored.
3. **In `.env`:** set `AHQ_SITE=agent-hq.home.arpa` and `ACME_CA=https://<your-ca>/acme/acme/directory`. The provisioner name is part of that path.
4. **Network:** step-ca must be able to reach the Docker host on port 80 for the ACME challenge, and `AHQ_SITE` must resolve to the Docker host in your DNS.
5. **Browsers:** your step-ca root needs to be trusted on the machines you browse from. If you already use step-ca certificates elsewhere, it is.

Plain HTTP on port 8000 is published for the Docker host itself only (`127.0.0.1`). While you're getting HTTPS working, set `AHQ_HTTP_BIND=8000` in `.env` to reach it from your LAN, then remove the setting. If you set `AHQ_PUBLIC_URL`, change it to the https address.

**Desktop viewers are behind the same sign-in.** Their ports are no longer published. Instead, Caddy serves each one at `https://<site>:8443/desktops/desktop-N/` (and sends `https://<site>/desktops/desktop-N/` there) and checks your Agent HQ session first (`forward_auth` to `/api/auth/verify`). The viewer also has [a password](desktops-and-workbenches.md#the-viewers-password), which Caddy fills in. Agent HQ sets each desktop's `SUBFOLDER` to match its path and fills in the agent's **Desktop viewer URL** when you give it a desktop.

The separate port keeps a page served by a desktop, which an agent controls, from acting in Agent HQ as you ([Security](security.md)). It uses the same name and certificate, so there's nothing to add to your DNS. If the host has a firewall, open the port; if something else uses 8443, set `AHQ_VIEWER_PORT` in `.env` to another one and run `docker compose up -d`.
