# Desktops and workbenches

Agents' own coding environments (Python, Go and Rust) and desktops: creating them, scripts with tools, and taking control of a desktop. Back to the [overview](../README.md).

## Workbenches: an agent's own coding environment

A workbench is a small container per agent that gives it somewhere to write and run code: Python, Go and Rust (with `rustfmt` and `clippy`), plus Node to check and run JavaScript. It's like a desktop, but for code instead of a browser. Each one (created under **Settings → Resources**) exposes an MCP server on `:8770` with these tools:

| Tool | What it does | Approval suggested |
|---|---|---|
| `run_python` | runs Python in the workbench's own virtual environment | ask |
| `run_shell` | runs a bash command in the workspace | ask |
| `try_in_terminal` | starts a terminal program in a real terminal, presses keys one at a time, and shows what each one changed on the screen; can save the screen as a picture | ask (follows your rule for `run_shell`) |
| `pip_install` | installs packages into the venv (they persist) | ask |
| `add_dependency` | adds Rust crates (`cargo add`) or Go modules (`go get`) to a project in the workspace | ask |
| `run_script` | runs a saved script by name, with JSON arguments | ask |
| `save_script`, `list_scripts` | saves a working script as a named, reusable tool | allow |
| `read_file`, `write_file`, `list_files` | files in the workspace; `read_file` can return a numbered range of lines | allow |
| `edit_file` | replaces one exact piece of a file (or every copy of it), so a small change doesn't mean writing the whole file again | allow |

**Storage.** Everything lives in the workbench's volume (`ahq-<name>`), mounted at `/work`:
- the agent's files, **one folder per chat** at `/work/chats/<chat id>`
- the venv at `/work/.venv`, so installed packages survive restarts and rebuilds
- saved scripts in `/work/scripts`
- the Go and Rust caches in `/work/.cache` (Cargo's crates, Go's module and build caches and its temporary build folder), shared by every chat, so a crate or module downloads once

**What's installed.** Python with `pytest` in the venv, Go, Rust (`cargo`, `rustfmt`, `clippy`, and on amd64 the `x86_64-pc-windows-gnu` target with MinGW to build Windows programs, about 570 MB), a C compiler, Node, a headless Chromium (`chromium-headless`), git, curl, jq, `zip`, `unzip`, `file`, `ps` and `pkill`, the PDF and SVG tools (`rsvg-convert`, poppler), and Tk with a virtual display, so an agent can build a desktop program with tkinter and test it with `xvfb-run -a python app.py`. Agents add Python packages, crates and Go modules themselves. System packages come only from the image: add them to `workbench/Dockerfile`. Programs can't be run from `/tmp`, so agents keep what they execute under `/work`.

**Each chat starts with an empty workspace.** Agent HQ names the chat on every workbench call (the `X-AgentHQ-Chat` header), and the workbench makes that chat's folder the workspace: the working directory for code and shell, the root for file paths, and where attachments go in and `send_from_workbench` takes files out. A new chat can't stumble on the last one's project and spend its turn going over that instead of the new task. Files stay with their chat, so coming back to a chat finds its work where it was left, and agents sharing a workbench share a chat's folder when they work in the same chat (a delegated task, say). The venv and saved scripts are shared across chats on purpose: those are meant to carry over. This is about focus, not security: `run_shell` can still `cd` anywhere in the volume. A client that names no chat (your own, or an older Agent HQ) gets all of `/work`, as before. The chat's folder is also in `$WORKSPACE`. Every tool reads a path the same way: a relative path is in the chat's folder, and an absolute one is taken as written (anywhere under `/work` except another chat's folder), so a project made with the shell at `/work/desktop` is the same `/work/desktop` to `read_file`, `edit_file` and `list_files`. `run_shell` runs `bash -c`, not a login shell, so the venv stays first on PATH and `python`, `pytest` and pip-installed tools run by name. `node` is installed to check and run JavaScript. A headless Chromium is installed as `chromium-headless` (Debian's `chromium-headless-shell`, started without Chrome's own sandbox, since the locked-down container can't start it and is itself the sandbox, and without relying on the 64 MB `/dev/shm`): browser tests, page screenshots (`chromium-headless --screenshot=shot.png --window-size=1280,800 file://$PWD/page.html`), PDF printing and tools such as archify find it through `CHROME_PATH`, `PUPPETEER_EXECUTABLE_PATH` and `ARCHIFY_CHROME`. Playwright for Python uses it with `executable_path=os.environ["CHROME_PATH"]`, so `pip_install playwright` needs no browser download. It adds about 500 MB to the image. `go`, `cargo`, `rustc`, `rustfmt` and `cargo clippy` are on PATH too: agents start a project with `go mod init` or `cargo new`, add dependencies with `add_dependency`, and build and test with `go`/`cargo` in `run_shell`. The Go toolchain is pinned in the image (`GO_VERSION` in `workbench/Dockerfile`, with `GOTOOLCHAIN=local`, so a `go.mod` asking for a newer Go fails instead of downloading one) and Rust is the latest stable when the image is built. Each project's build output (Rust's `target/`) stays in the project's folder and can grow to hundreds of MB, so delete old ones from the shell when space matters. When `edit_file`'s text matches a unique block of whole lines except for leading spaces (copied a level too deep from `read_file`'s numbered lines, say), it applies the edit with the new text shifted to match and says so; in a Python file only if the file still compiles. Otherwise, when it can't find its text, it shows the file's lines lined up with the text it was given and the first line that differs. `read_file` returns at most 24,000 characters of a file at once; a longer file is cut there and ends with an outline of its definitions (Python, JavaScript, Rust and Go functions, types and the like, and Markdown headings) and their line numbers, so the agent reads the part it needs instead of the whole file. The workbench's instructions steer agents to `read_file` over `cat`/`sed`/`head` in the shell, and to make independent calls together in one response, since every response is a model request. Files from before this change are still at the top of `/work`, out of every chat's sight; delete them from the workbench's shell when you no longer need them.

**Limits.**
- **Runs:** each run has a timeout (default 120 seconds; an agent can ask for up to 30 minutes), and the run and any processes it started are killed when it's reached. A first Rust build that compiles many crates usually needs more than the default, which the workbench's instructions tell agents. Cargo builds two crates at a time to match the CPU cap. Output is capped at 20,000 characters.
- **Container:** it runs as an unprivileged user with a read-only root filesystem and no Linux capabilities, capped at 2 CPUs, 2 GB of memory and 512 processes.

**The network is off by default.** A workbench is only on the internal `workbench` network, which has no route to the internet or your LAN. Its one way out is the `egress` proxy (`deploy/egress/egress_proxy.py`). Each workbench signs in to it with its own name and token (its `HTTPS_PROXY`), so the proxy knows whose rules apply:
- **Every workbench** may reach the defaults: out of the box, PyPI (`pypi.org`, `files.pythonhosted.org`) so `pip_install` works, crates.io (`index.crates.io`, `static.crates.io`) for Cargo, and the Go module proxy (`proxy.golang.org`, `sum.golang.org`) for Go. A Go module the proxy doesn't serve (a private repository) is fetched from its own host, which shows up under blocked requests until you allow it. If you saved your own defaults before Go and Rust were added, the new registries are added to your list once; remove any you don't want and they stay removed. Change them under **Settings → Resources → Network**.
- **One workbench** may also reach its own rules, under **Network** on its page.
- **Internet and LAN access**, ticked on a workbench, lets it reach everything directly.

A rule is one of: a host (`pypi.org`, ports 80 and 443), `*.github.com` (the domain and its subdomains), `host:port` (`gitea.home.arpa:3000`, or `host:*` for any port), an address (`192.168.10.5`), or a network (`192.168.10.0/24:443`; host names that resolve into it count too, and the proxy connects only to those addresses). Rules apply within seconds, without restarting anything: the proxy reads them from Valkey (`AHQ_REDIS_URL`), where `hq` writes them.

**Blocked requests.** The proxy logs what it refuses. Each workbench's page lists its recent ones with an **Allow** button, and the Network page lists all of them with **Allow for <workbench>** and **Allow for all**. So you can let an agent try something, see what it needed, and allow just that.

The proxy carries HTTPS (CONNECT) and plain HTTP, which covers tools that use `HTTPS_PROXY`/`HTTP_PROXY`: pip, cargo, go, git over HTTPS, curl, requests, httpx. Other connections (SSH, database clients, raw TCP) have no way out except **Internet and LAN access**. A workbench whose container predates its token signs in as nobody and gets only the defaults; its page says so, and **Recreate** fixes it (its files are kept).

**Set one up:**
1. Build the image and start the proxy: `docker compose --profile images build` and `docker compose up -d egress`.
2. Under **Settings → Resources**, click **+ New** next to *Workbenches*, or **+ Its own workbench** on the agent's page. See [Desktops and workbenches](#desktops-and-workbenches).
3. Its code tools already ask for approval (see the table above). Change that per tool under its server's **Approvals** on **Settings → Tool servers**.

### Launch check

Tests can pass on a program that doesn't start. With **Launch check** on (Settings → Agents → Workspaces, under **Workbench settings**), a program the agent sends with `send_from_workbench` is first built and started on its workbench. No model is involved in the verdict.

| Setting | What happens |
|---|---|
| **Off** (the default) | Programs are sent as they are |
| **Warn me** | The file is always sent, marked with the result |
| **Send back to fix** | A program that doesn't start isn't sent: the agent gets the error and its output, to fix and send again. After three tries it is sent, marked **Failed launch check** |

**What is checked:** Go and Rust projects, Python programs, and built programs (`.exe` and Linux binaries), sent as files or inside a `.zip` or `.tar`. An archive is unpacked into an empty folder and started from there, so a file missing from it shows. Other files are sent as before, with no mark.

**How:** the program is built, then started with no arguments in a real terminal for 8 seconds (`WORKBENCH_LAUNCH_SECONDS`). Still running, finished with exit code 0, or stopped with a usage message counts as starting. A build error, a crash or any other exit code doesn't.

**Frozen windows.** A program that opens a window (Go, Rust and Python libraries such as Ebitengine, Fyne, macroquad, winit, egui, tkinter and pygame, and Windows programs that aren't console ones) runs on a virtual screen, which is watched. Once the picture has settled, the check presses Enter, Space, the arrows, Tab, A and D. When nothing on the screen changes, or no window opens, the file is marked *Starts, but nothing moves*. With **Send back to fix** it goes back to the agent once, since some programs are meant to be still: sent again, it goes through with the mark.

**Keys nobody tried.** A program that's worked with single keys in a terminal (a menu, an editor, a dashboard, a game) can start fine while its keys do nothing. If the agent hasn't used it with `try_in_terminal` since its code last changed, it's marked *keys not tried*. With **Send back to fix** it goes back once, so the agent presses the keys and looks at what they do, or tells you which ones nobody has tried. Programs that read whole lines aren't affected. For a program that only runs on Windows, the check goes by its source code.

`try_in_terminal` also says when a program's rows come out as a **staircase**, each starting where the one above ended: in raw mode a line ended with `\n` alone only moves down, which Linux and macOS terminals show and Windows consoles can hide. For a program that quits on the last key, its picture and `last_screen_while_running` show the last screen before it did, not only its goodbye.

**On which systems:** Rust projects on both Linux and Windows (see below). Others on Linux, and on Windows too when a Go project has code for it (a `_windows.go` file, a `windows` build tag, or a check of `runtime.GOOS`) or opens a window (Ebitengine, Fyne, SDL, raylib and the like), or the file is an `.exe`. Programs with a window get a virtual display. Windows programs run under Wine, which is in the workbench image on amd64. The first one takes a minute or so longer while Wine sets up its folder in the workbench's volume (about 700 MB in `/work/.cache/wine`).

**Rust projects** are built and started on Linux and on Windows, whatever they are. For a program meant for one system only, name it in `Cargo.toml`; the other one then shows as not checked, with that reason:

```toml
[package.metadata.launch-check]
systems = ["linux"]   # or ["windows"]
```

They are debug builds, with the stable Rust in the image. The first check of a project compiles all its crates twice and can take minutes; the compiled crates are kept in `/work/.cache/launch-rust` (emptied when it passes 5 GB), so later checks are quick. Each build may take 10 minutes. A build that takes longer, or a program that needs something the workbench lacks (a system library, a newer Rust, a sound device, a graphics card), is marked as not checked, not as failed. The Windows build uses Rust's GNU toolchain (`x86_64-pc-windows-gnu`), while Rust on Windows itself usually uses Microsoft's, so a crate that only works with one of the two can behave differently there.

**With several programs**, the one at the top of the project or named like it is started (`cmd/galaga` in a Go module `galaga`; `tetris.py` in `tetris.zip`; `default-run` in a Rust project), and the others only have to build. When none stands out, a Go or Rust project's programs are all started, up to three.

**In Phoenix**, each check is a `launch check` span inside the `send_from_workbench` call, with what it found on each system.

**The mark** shows beside the file in the chat and in Outputs: *Starts on Linux and Windows*, *Starts on Linux, keys not tried*, *Failed launch check on Windows* (hover for the output), or *Not launch checked* with the reason. A system that couldn't be checked is always named, never hidden behind one that passed. Not checked: Windows behaviour of Python programs, a project with more than three programs and no clear main one, and Windows programs and Windows builds of Rust projects on an arm64 host.

**Good to know:**
- It shows that a program starts and that its window isn't frozen, not that it works.
- It runs the agent's code without an approval card, even when `run_shell` and `run_python` are set to ask. The program runs inside the workbench's limits, and isn't given the proxy settings that lead out of it, but it is the same container, not a second sandbox.
- A program that needs a server or a device the workbench can't reach fails the check; with **Send back to fix** it arrives marked after three tries.
- With the check on, `create_file` can't be used to pass a `.py`, `.go` or `.rs` file around it: **Send back to fix** has the agent send it from the workbench, and **Warn me** marks it as not checked.
- Sub-agents follow the setting of the agent that made them.
- A workbench on an older image can't check; files are marked as not checked until it moves to the new image ([Automatic recreate](#automatic-recreate-after-a-rebuild)).

## Scripts with tools: many tool calls in one step

Some jobs take many tool calls: list 40 VMs, check each one's backups, summarise. Done call by call, that's 40-odd model requests, and every result piles into the model's context window, which on a small local model means slow turns and trimmed history. With **Scripts with tools** ticked on an agent (Settings → Agents → Workspaces), the agent can instead write one Python script and run it with `run_with_tools`. The script calls the agent's tools as functions, the loop runs on the workbench, and only what the script prints (plus anything it hands to `tools.result(...)`) comes back to the model.

```python
vms = tools.labtools_proxmox_list_vms()
stale = [v["name"] for v in vms if tools.labtools_backup_status(vm=v["name"])["age_days"] > 7]
print(f"{len(vms)} VMs, {len(stale)} without a backup this week: {', '.join(stale)}")
```

**What the script can call.** The `tools` module has a function for each tool on the agent's tool servers, with the names and arguments the agent already sees (`tools.list_tools()` prints them). Workbench and desktop tools aren't in it: the script runs on the workbench already, so it reads and writes files with plain Python. A call that fails or is denied raises `tools.ToolError`.

**Same rules as a direct call.** Each call from the script goes through Agent HQ exactly as if the agent had made it:
- **Approvals:** a tool set to Ask me raises the usual approval card, and the script waits for your decision. Denied, it gets a `ToolError`.
- **Blocked tools** aren't in the `tools` module, and a call to one is refused.
- **Work started by a webhook or MQTT message** asks before any tool not marked read-only, as usual.
- **The script itself** is code on the workbench, so it follows that workbench's rule for `run_python`: Ask me by default (one approval card for the script), Allow, or Block, which turns scripts off too.
- **Visibility:** every call shows in live activity and the run's trace. In Phoenix, each one is a `script_tool <name>` span under the `run_with_tools` tool span.
- **The network:** the script's own code runs in the workbench container under its network rules (see above); only its tool calls leave it, through Agent HQ.

**How it works.** The workbench has no route to Agent HQ, and doesn't get one. Its script's tool calls wait in a queue on the workbench, and the Agent HQ worker running the turn collects them over the workbench's own MCP connection (`ahq_script_poll`), runs each one through the agent's toolsets, and sends back the result (`ahq_script_reply`). These `ahq_*` tools are hidden from agents.

**Limits.**
- **Run time:** the `timeout` the agent gives (default 120 seconds, up to the workbench's `WORKBENCH_MAX_TIMEOUT`, 1800). It counts only the script's own time, not time spent waiting on tools or on you to approve something. At the limit, the script and its processes are killed and the agent is told.
- **Tool calls per script:** 200 (`WORKBENCH_SCRIPT_MAX_CALLS`). Past that, each call raises `ToolError`.
- **Output:** 20,000 characters (`WORKBENCH_MAX_OUTPUT`), for printed output and for the structured result.
- **Stopping the turn** stops the script. If Agent HQ stops collecting a script's calls for 3 minutes (`WORKBENCH_SCRIPT_ABANDON`), say because a worker died, the workbench kills it. While a call is waiting on you or on a slow tool, Agent HQ keeps pinging the workbench, so a long wait doesn't count.

Scripts can't do anything the agent couldn't do itself. The `ahq_script_*` tools come with the workbench image: a deploy rebuilds it, and each workbench moves to it by itself when idle (see [Automatic recreate](#automatic-recreate-after-a-rebuild)).

## Desktops and workbenches

Desktops and workbenches are **resources**: one container each, plus the tool servers it serves. Package servers from the MCP server catalog are resources too (see [Package servers](tools.md#package-servers)), and so are lab tools instances (see [Lab tools](labtools.md#running-instances-from-the-ui)). You create them in the UI and give them to agents. Tools that aren't anyone's in particular, like MQTT or the web reader, stay plain tool servers. Tick **All agents** on one under **Settings → Tool servers** and every agent gets it without you ticking it on each.

**Create one.** Under **Settings → Resources**, click **+ New** next to *Desktops* or *Workbenches*. Or, on an agent's page, click **+ Its own desktop** / **+ Its own workbench**. Agent HQ then:
1. picks the next free name (`desktop-2`, `workbench-3`…);
2. creates and starts the container through the Docker API (a desktop with 1 GB of shared memory; a workbench read-only, without capabilities, on the internal network behind the egress proxy, capped at 2 CPUs, 2 GB and 512 processes) with a named volume `ahq-<name>` for its data;
3. registers its tool servers: a desktop's screen (`:8765`) and browser (`:8931`, Playwright, unprefixed), or a workbench's `:8770`;
4. ticks them on the agents you chose, and sets a desktop's **Desktop viewer URL** to `/desktops/<name>/` (Caddy routes any `desktop-<number>`, on [a port of its own](deployment.md)).

**Dedicated or shared.**
- **Dedicated:** one agent's own. Agent HQ refuses to give it to another agent, whether from the Resources page or by ticking it on the agent's page.
- **Shared:** any number of agents. A shared workbench is shared files. A shared desktop is used by **one conversation at a time**. The first desktop call takes it. Calls from other conversations wait up to `AHQ_DESKTOP_LEASE_WAIT` seconds (600) and then report it busy. It's let go when that run ends, or `AHQ_DESKTOP_LEASE_TTL` seconds (300) after its last desktop call. Agents delegating within the same conversation share it without waiting. **Take control** pauses the desktop for every agent that has it.

On an agent's page, **Workspaces** lists its possible desktops and workbenches, and **Tool servers** lists everything it can call, lab tools instances and package servers included. Tick one to give it to the agent (all of a resource's servers go together); dedicated ones belonging to someone else are greyed out.

Settings that only matter with a workspace show under **Workspaces** once one is ticked: **Workbench settings** (Scripts with tools, Launch check) and **Desktop settings** (the viewer URL and, with a vision model, how it clicks). Untick it and they're hidden and have no effect; their values are kept for when the agent gets one again. A workbench you run yourself and registered as a tool server counts when its name, address or command has `workbench` in it, or it's on port 8770.

**Running them.** The resource's page has **Start**, **Stop**, **Restart**, **Recreate** (a new container from the current image, same data, e.g. after `docker compose --profile images build`) and **Delete**. Delete takes it from its agents and removes its tool servers and container. Its data volume goes only if you say so. Otherwise a new desktop with the same name picks it up again.

### Their tool servers' token

Each desktop and workbench has a bearer token of its own. Agent HQ makes it, gives it to the container when it creates it (`AGENT_HQ_TOOL_TOKEN`), and sends it with every call; there's nothing to set. The tool servers refuse any call without it (401), so code in one container can't call another's tools and get around your approvals. On a desktop that covers the screen server (`:8765`) and the browser (`:8931`): Playwright MCP has no token check, so it listens only inside the desktop, behind a small proxy that does (`desktop/playwright_proxy.py`).

- **Desktops and workbenches made before this** check nothing until they're recreated on the new image. They move by themselves once idle (see below), desktops a little later than workbenches, and their page says so until then. Data is kept either way.
- **The token stays the same** when a container is recreated, is stored encrypted, and can't be lost by editing the tool server.
- **Containers you run yourself** in docker compose check nothing unless you set `AGENT_HQ_TOOL_TOKEN` on them and add the matching `Authorization: Bearer <token>` header to their tool servers. **Take over** does it for you.
- **Refused calls** are in the container's log (`docker logs ahq-desktop-1`). They aren't reported to the [sentry](sentry.md): its report folder is shared, and an agent's own container shouldn't be able to write there.

### The viewer's password

A desktop's viewer (ports 3000 and 3001 in its container) asks for a password too, so another container can't watch or drive the desktop by connecting to it directly. You never type it: when you open a viewer, Caddy asks Agent HQ whether you're signed in, gets that desktop's password with the answer, and adds it to the request. Agent HQ makes the password from the desktop's token and sets it as `CUSTOM_USER` and `PASSWORD` when it creates the container.

- **Updating:** Caddy has to reload its configuration before you recreate a desktop, or the viewer asks you for a password. [Auto-deploy](auto-deploy.md) reloads it for you. By hand: `docker compose exec caddy caddy reload --config /etc/caddy/Caddyfile`.
- **If you use a proxy of your own,** serve the viewers on another port or name than Agent HQ, pass on the `Authorization` header from the answer of `/api/auth/verify`, and send the original path to it as `X-Forwarded-Uri`.

### Automatic recreate after a rebuild

A running container keeps the image it was made from, so rebuilding the images (`docker compose --profile images build`, which [auto-deploy](auto-deploy.md) runs when `workbench/`, `desktop/`, `mcp-runner/` or `labtools/` change) doesn't change what's running by itself. Agent HQ closes that gap: every minute it compares each running workbench, desktop, package server and lab tools instance with its image, and recreates the ones on an older image (or without their tool server token), the same as the **Recreate** button, so files, installed packages and saved scripts stay.
- **Only when idle.** It waits until no agent that has the resource (sub-agents included) has a job queued or running. A turn waiting on your approval is still running, so it waits for that too.
- **No half-made connections.** While a container is being replaced, it's flagged in Valkey, and a turn that starts then waits for the new container instead of failing to connect.
- **Desktops wait longer,** because recreating one closes its browser: saved sign-ins and files are kept, open tabs and half-filled forms aren't. A desktop is recreated only when no agent has work, you don't have control, no agent is waiting for you to take it, and nobody has its viewer open, all for 10 minutes (**Desktops: only after idle for**). If the viewer can't say whether it's open, the desktop is left for you to **Recreate**. To always do it yourself, untick **Desktops** under **What moves by itself**.
- **Left alone:** stopped containers (you stopped them), and ones docker compose runs (take them over first).
- **Settings:** these are on **Settings → System → Desktops**, where you can also turn it off. `AHQ_AUTO_RECREATE_INTERVAL` (60 seconds) in `.env` sets how often it checks.

**Docker access.** The `docker-proxy` service gives `hq`, and nothing else, a Docker API limited to containers, images, networks and volumes (`AHQ_DOCKER_URL=http://docker-proxy:2375`). The images come from compose: the build-only services `desktop-image` and `workbench-image` (profile `images`, so they never run) build `agent-hq/desktop:latest` and `agent-hq/workbench:latest` (`AHQ_DESKTOP_IMAGE` / `AHQ_WORKBENCH_IMAGE`). Plain `docker compose up --build` skips them: after changing `./desktop` or `./workbench`, run `docker compose --profile images build`, then **Recreate** each desktop or workbench. Containers join `agent-hq_default` (desktops) or `agent-hq_workbench` (workbenches) under their name (`AHQ_RESOURCE_NETWORK` / `AHQ_WORKBENCH_NETWORK`, for another compose project name). Without Docker access, the page still registers tool servers and tracks resources, but you run the containers yourself. Anyone who controls `hq` can start containers on this host, so leave `docker-proxy` out if you'd rather not allow that.

**Desktops you already run in compose.** The page lists `desktop-N` / `workbench-N` it finds (from tool servers pointing at those hosts, and from compose services) under **Import**. Importing makes each one a resource for its existing tool servers and agents. Compose keeps running the container: Start/Stop work, Recreate doesn't. To hand it over, click **Take over**: Agent HQ reads the compose container's data mounts and replaces it with its own container on the same data (bind mounts such as `./desktops/desktop-1` included). Then delete its block from `docker-compose.yml` (and its volume from the `volumes:` list, which keeps the data but stops `docker compose down -v` deleting it) before your next `docker compose up`, which would otherwise start a second one. `docker compose up -d --remove-orphans` cleans up a block you deleted without taking it over first. **Detach** forgets an imported one and leaves its tool servers as plain ones.

**One host.** Resources run on the Docker host next to `hq`. The workers that run their agents must be on that host too (any pool there: compose workers reach both networks).

Agents that use desktop tools need a vision-capable model. Anyone who can open a viewer can use whatever sessions the agent's browser is logged in to. That's why viewers are reachable only through Caddy, signed in to Agent HQ. For local development without Caddy, give the desktop `ports: ["3000:3000"]` and `SUBFOLDER: /`.

## Taking control of a desktop

You can drive an agent's desktop yourself: to log in to a site, solve a CAPTCHA or enter an MFA code. That way the agent works with an authenticated session and never sees your password.

```mermaid
sequenceDiagram
    actor You
    participant UI as Chat UI
    participant API as API process
    participant VK as Valkey
    participant W as Worker (agent's run)
    participant D as Agent desktop

    W->>W: agent hits a login page
    W->>VK: request: "Log in to the Zabbix web UI"
    W-->>UI: banner: agent needs you on its desktop
    Note over W: waits (worker slot released)
    You->>UI: Open desktop and take control
    UI->>API: take
    API->>VK: control = you
    Note over W,D: any desktop tool call now returns "paused"
    You->>D: log in through the desktop viewer
    You->>UI: Hand back ("logged in, 2FA done")
    UI->>API: release
    API->>VK: clear control, push hand-back note
    VK-->>W: note
    W->>D: screenshot, continue the task
    W-->>You: result in the conversation
```

- **When the agent asks.** Agents with a desktop get an `ask_user_to_take_over(reason)` tool and are told to use it, never to ask for passwords in chat. The request appears as a banner in the conversation. The agent waits for up to `AHQ_HANDOFF_TIMEOUT` seconds (30 minutes by default), giving up its worker slot while it waits. When you hand back, it continues with your note.
- **When you step in on your own.** **Take control** on the desktop panel pauses the agent at any time. While you have control, every call to that desktop's tools, screenshots included, is refused. So the agent neither fights you for the mouse nor sends what you're typing to its model provider. If the agent ran into the paused desktop mid-task, **Hand back** wakes it in that conversation to carry on.
- **A forgotten takeover can't block an agent forever.** Control expires after 24 hours.

Credentials typed into chat are stored in the transcript, the conversation history and possibly your traces. Logging in yourself on the desktop keeps them out of all three.
