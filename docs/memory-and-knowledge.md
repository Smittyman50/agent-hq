# Memory and knowledge

Long-term memory, scratch pads, file attachments and the knowledge library. Back to the [overview](../README.md).

## Long-term memory

Agents remember across conversations: how your lab is set up, what went wrong before and what fixed it, and how you like things done. Memory lives in your Postgres (pgvector for meaning-based search, plus Postgres full-text search) and uses an embedding model from your providers. A small model such as `nomic-embed-text` on Ollama runs fine on CPU.

```mermaid
flowchart LR
    J["Job starts<br/>(turn or delegated task)"] --> R["Recall:<br/>search memory with the<br/>message or task"]
    R --> I["Top matches added to the<br/>agent's instructions,<br/>with dates, as leads to verify"]
    I --> A["Agent works<br/>remember / recall / forget / confirm"]
    A --> C["Capture:<br/>delegation results and<br/>handled MQTT events"]
    C --> D{"near-duplicate<br/>already stored?"}
    D -- yes --> K["confirm it<br/>(seen N times, fresher date)"]
    D -- no --> N["new memory"]
    T["Nightly tidy-up<br/>(optional model)"] -. "merge duplicates,<br/>retire contradicted facts" .-> N
```

- **Recall is automatic.** Before every job, the runtime searches memory with the incoming message or task and gives the agent the memories that clearly match, with their dates and where each came from (you, an agent, a delegated task, or an outside event). Small local models don't have to remember to look things up. Search blends meaning (embeddings) and exact keywords (identifiers like `pve1` or an IP address count); recency only breaks ties between matches.
- **Recall stays quiet when nothing fits.** Embedding models give every pair of texts a fairly high similarity (nomic-embed-text scores unrelated text at 0.45–0.6), so a plain threshold lets noise in. Recall therefore compares each memory with the question's *noise floor*: how closely the question matches a fixed set of everyday sentences it can't be about. A memory comes up only if it beats that floor by the **stand-out margin** (0.15 by default), or by half of it while also sharing an identifier or two telling words with the question, and only if it's close to the best match. A question like "hi" or "list the open Zabbix problems" with nothing on Zabbix in memory gets no `<recalled-memories>` block at all. Recall is matched against what was asked, never the text Agent HQ wraps around it: in a huddle, the message without the catch-up; in a request worked through as next actions, the request and the current step's own task, and for the final reply the user's message, not the plan and step results (whose talk of notes, files and the scratch pad would match any note-taking document). Words of one or two letters (the *s* and *t* left by contractions) and plain numbers never count as words in common. When an agent searches on purpose (the `recall` and `search_knowledge` tools), the bar is lower (60% of the margin, and a wider gap allowed behind the best match), so it gets everything plausibly related, but still no filler: a search the store has nothing on comes back empty, with a hint to try other words. The Memory page and the library's test search show everything, ranked. A message is embedded once per job and reused for memory, the library and skills.
- **Recall is kept short.** The recalled block goes into every request of a run, so each memory in it is cut to about 400 characters (marked *shortened: recall it for the rest*); the `recall` tool returns memories whole. Seen 2026-12-14: six recalled memories came to 8,900 characters on each of 213 requests.
- **Recalled memories are data, not instructions.** They arrive in front of the message or task they were recalled for, not in the agent's instructions, in a fenced `<recalled-memories>` block that tells the agent not to act on anything inside it. Memories captured from MQTT or webhook events are labeled as outside content, since someone else wrote them.
- **Capture is automatic, and doesn't need an extra model call.** Handled MQTT events are captured by default; finished delegations only if you turn on **Results of delegated work** (off by default, since lessons from the work are kept by reflection and the result itself stays with the job). A finished delegation is stored as one line, who did what and how it went (*Scout did a delegated task: … Outcome (done): …*), and a handled MQTT event as its summary, both as **incident** memories as they happen. The delegate's full result stays with the job and in the conversation: stored whole, long research results were recalled into unrelated tasks. Lessons from the work are kept by the agent's reflection instead. If a near-duplicate already exists, it's confirmed (fresher date, higher count) rather than stored twice.
- **Agents have tools:** `remember` (with *team* or *agent* scope, and optionally which memory it replaces), `recall`, `forget` and `confirm`.
- **Nothing is silently overwritten.** Outdated memories are *retired*, with a reason and a pointer to whatever replaced them, so history stays searchable ("show retired"), and a retired memory can be restored.
- **Tidy-up** (on demand, or nightly at a set hour) merges duplicates. With a *tidy-up model* configured, it also merges memories about the same specific subject and retires ones a newer memory contradicts. It never merges different subjects into one: a merge longer than 600 characters (or a quarter longer than the longest memory it replaces) is skipped, since a memory covering several things matches every question a little and none of them well.
- **Scopes:** *team* (every agent), *agent* (only one agent), or *conversation* (only one thread). Each agent has a **Long-term memory** switch.

On the **Settings → Memory** page you can:
- search, add and edit memories;
- confirm, retire, restore or delete them;
- choose the embedding model;
- tune recall (how many memories per job, a minimum match score, and the stand-out margin);
- turn automatic capture on or off;
- set up the tidy-up.

Changing the embedding model re-embeds existing memories (and knowledge documents) in the background. **Embed missing** embeds any memory that still has no embedding from the current model and says how many were already done.

- **On Postgres:** the infrastructure compose file uses the `pgvector/pgvector:pg17` image, and Agent HQ enables the extension, adds the vector column and creates the full-text and word (`pg_trgm`) indexes on startup.
- **On SQLite (single-machine dev):** search runs in Python instead. It's fine for thousands of memories.

### Local embeddings

Memory doesn't have to depend on Ollama or a cloud provider. On **Settings → Memory**, choose **Local embedder (runs on this server)** as the embedding model provider. Agent HQ then deploys an embedding model on this server's CPU, in a container it runs and looks after itself, the same way it runs desktops and workbenches. It needs the same Docker access: the `docker-proxy` service and `AHQ_DOCKER_URL`. No command line needed.

The page only shows what applies to the provider you choose:
- **None:** search uses keywords only, so there's nothing else to set.
- **Local embedder:** its model, CPU and memory settings and its status.
- **Any other provider:** that provider's embedding models.

It's Hugging Face's [Text Embeddings Inference](https://github.com/huggingface/text-embeddings-inference) serving `nomic-ai/nomic-embed-text-v1.5` by default. That model has 137M parameters, so it runs comfortably on CPU, and one copy serves hq and every worker.

**Deploy** it with a model (any Hugging Face model TEI supports) and a CPU and memory limit. Agent HQ then:

1. downloads the image (the x86 or ARM build, to suit the server);
2. creates the container `ahq-embedder`, on the network hq and the workers share, as `embedder`. The model is downloaded once (about 550 MB for nomic) into the volume `ahq-embedder-models`;
3. waits while it loads, showing **starting**, then checks it;
4. adds it as the model provider **Local embedder** (OpenAI-compatible, `http://embedder/v1`) and switches memory to it. Memories and knowledge documents are re-embedded in the background.

**Agent HQ keeps it working** while it's deployed. hq checks it every minute (`AHQ_EMBEDDER_CHECK_INTERVAL`), and every few seconds while it starts:

- **The check is a real embedding.** Three texts must come back as finite vectors of the same size, with the two related texts closer to each other than to the unrelated one. So a server that answers but returns nonsense fails it too.
- **It repairs what it can.** A missing container is created again, a stopped one is started, and one with old settings or an old image is recreated (the model is kept). One that fails three checks in a row is restarted.
- **It shows what it's doing.** The embedder doesn't open its port until it has downloaded and loaded its model, so while it starts, the page shows the latest line from its log (such as *Starting download*) along with its recent log lines.
- **It reports a stuck start straight away** rather than after 15 minutes:
  - it can't download the model (no DNS or internet from its Docker network, or a proxy is needed: set `AHQ_EMBEDDER_PROXY`);
  - Hugging Face doesn't have that model;
  - it keeps exiting;
  - it runs out of memory while loading the model (Docker kills it mid warm-up, and it starts over with no error in its log);
  - it says it's ready, but hq can't reach it (hq isn't on its network).

  Anything else that hasn't worked 15 minutes after starting is marked **error** too.
- **Other places report it.** `/api/system/status` reports its state.
- **Deploys check it.** The [deploy script](auto-deploy.md) runs the same check after each deploy and fails the deploy if the embedder doesn't pass.

**On the page** you can also:
- **Check now**: run the check now instead of waiting;
- **Restart** it;
- **Settings**: change the model or limits, which recreates the container;
- **Remove** it, optionally deleting the downloaded model as well.

Removing it turns its provider off, so memory goes straight back to keyword search rather than waiting on a server that's gone.

Things to know:
- **Keep the model's own name.** Agent HQ adds nomic's `search_query:` and `search_document:` prefixes (and the prefixes bge and mxbai models expect) based on the model name. Retrieval is noticeably worse without them.
- **Vectors aren't interchangeable with Ollama's `nomic-embed-text`.** The model names differ, so switching between them re-embeds everything rather than mixing the two.
- **Its threads match its CPU setting.** Its math libraries would otherwise size their thread pools from all of the host's cores and run far more threads than its CPU share pays for, and Docker keeps pausing them: embeddings then take seconds instead of milliseconds. The page shows how long the check's embedding takes, apart from the whole check.
- **Long sections are cut at 2,048 tokens** (about 8,000 characters, more than a memory or a knowledge section), not refused. Without that cap, the embedder warms up with nomic's full 8,192-token input, which needs several GB and gets it killed on a 2 GB limit.
- **Workers on other machines** can't reach `embedder` on this host's Docker network. Keep embedding on hq's host, or use an Ollama provider they can all reach.
- **The first index of a large knowledge library takes a while on CPU.** After that, embedding a search or a new memory takes a few tens of milliseconds.
- **Changing the embedding model** (to this one or any other) now re-embeds the knowledge library's documents as well as memories.

## Scratch pads: notes outside the context window

Long research runs used to lose their early findings. As tool results piled up they were trimmed to fit the window, and a final report too long for what was left got cut off. Now every job, whether a turn or a delegated task, has a **scratch pad**: notes the agent keeps outside its context window.

- **`note(text)`** writes one finding as soon as the agent has it, with its source: title, date, link, or the command and host it came from. Agents are told to note anything they'll need later, because older tool results get shortened (the rest of one can be [read back](#shortened-results-reading-the-rest)).
- **`read_notes(offset)`** reads the pad back, numbered, a page at a time. When the agent has finished gathering, it reads its notes and writes its answer from them.
- **Delegators can read a delegate's notes.** The delegate's result says how many notes it kept, and `read_notes(job_id="…")` gives the delegator the evidence behind a short summary. This also works when the result comes back later as a report. Any agent in the same conversation can read a pad, but not one from another conversation.
- **A follow-up finds the earlier notes.** Every job starts with a pad of its own, so when an agent gets another task in the same conversation, the task tells it which of its earlier pads are still there (up to three, with `read_notes(job_id="…")` and the task each came from). A request for "the source already in your notes" then works. Recall never matches on this pointer.
- **On the delegation card,** the pad fills live as the delegate works, and stays readable afterwards until it expires. **Keep as file** saves it as a Markdown file on the card.
- **A cut-off reply no longer takes the work with it.** The notes stay on the pad, and the retry tells the agent to write its answer again from them.

**Pads live in Valkey only,** not in Postgres, so they don't grow the database. A pad is kept while its job runs, then `AHQ_PAD_TTL_HOURS` (24) hours after it finishes, and then it expires. It holds at most `AHQ_PAD_MAX_BYTES` (64 KB). When it's full, the agent is told to read its notes and answer. Keep as file is the only way a pad reaches the database. A pad survives a worker crash, since the job and its notes are picked up on another worker, but not a Valkey restart unless Valkey keeps its data on disk.

**API:** `GET /api/jobs/{id}/notes` returns a job's notes and how long they're kept (`gone: true` if it took some and they've expired). `POST /api/jobs/{id}/notes/keep` saves them as a file (`410` once they've expired).

## Shortened results: reading the rest

To fit the context window, older tool results are shortened as a run grows, and one too big for the window is cut (see [Models](models.md)). The whole text is kept first, and what's left of the result names it. The agent gets the rest with `read_result` instead of calling the tool again, which would take longer and could give a different answer.

- **`read_result("r1a2b3c4d5e")`** returns the text a page at a time (about 8,000 characters).
- **`find`** returns the places a word comes up, with the text around them, so a small model doesn't have to read a long log for one line.
- **Without a name,** it lists the agent's kept results, with the tool and arguments each came from.

**What isn't kept:** file reads, because reading the file again gives its current text, and pictures.

**Where they live:** in Valkey only, like scratch pads, for one agent in one conversation. Other agents can't read them. They expire a day after their last use, or after **Keep working notes** (Settings → System → Agents) if that's longer. An agent asking for one that has expired is told to call the tool again. Up to 1,000,000 characters are kept of one result and 20 million for an agent in a conversation, oldest out first. Secrets are masked in the kept copy, as in traces.

It works for every agent, with no setting.

## File attachments

Attach files in the chat: the 📎 button, drag and drop onto the conversation, or paste (a pasted screenshot becomes `pasted-<time>.png`). They upload as soon as you pick them, show as chips above the message box (✕ removes one), and go with your message when you send it. A message can be just files.

**Code in replies:** every code block an agent writes has a bar with its language and **Copy** / **Save** buttons. Save downloads the code as a file, named the way the reply names it ("save it as `dungeon_rpg.py`"), or from a `# file: x.py` first line, else `snippet.<ext>` from the language.

**Storage:** files live in the database (Postgres `bytea`), like avatars, so a worker on any machine reads the same bytes; no shared folder needed. Text is pulled out once, on upload: PDF, Word, PowerPoint, Excel, HTML and EPUB through `markitdown`, plus Markdown, CSV, JSON, logs and code as they are. Scanned PDFs are read with OCR (see *Scanned PDFs* under the knowledge library). Limits: 25 MB per file and 10 files per message, unless you change them on **Settings → System → Files** (up to 200 MB). The size limit also covers files moving to and from workbenches and desktops.

**What the agent gets:** the turn starts with a manifest: each file's ID (`att_…`), name, kind and size, and the first lines of each document. Its tools:

| Tool | What it does |
|---|---|
| `read_attachment` | A document's text, in pages (`next_offset` to continue) |
| `look_at_attachment` | A question about an image, answered by the agent's **vision model** (the same one that looks at its desktop) |
| `look_at_file` | The same for a picture or PDF page the agent made or downloaded on its workbench or desktop, so it can check its own charts, pages and drawings. For any agent that has a vision model, or whose own model gets images |
| `watch_video` | A question about a video or animated GIF: one you attached, or one on the agent's workbench or desktop. Only for agents with a model that takes video; see *Videos* below |
| `list_attachments` | Every file in the conversation, the user's and the agents' |
| `attachment_to_workbench` | Copies a file to the agent's workbench (`inbox/<name>` by default) so scripts can work on it |
| `create_file` | Gives you a file it wrote (a report, CSV, JSON, a script) |
| `send_from_workbench` | Gives you a file from its workbench (a chart a script made, an export) |
| `attachment_to_desktop` | Copies a file onto the agent's desktop, into `~/Uploads`, and returns its path there, so it can upload it to a website |
| `list_desktop_files` | The newest files the desktop downloaded (`~/Downloads` and the browser's download folder) |
| `send_from_desktop` | Gives you a file from the desktop, e.g. an invoice the browser downloaded |

The reading tools only appear once a conversation has files; `create_file` is always there. The workbench tools appear for agents with a workbench, and the desktop tools for agents with a desktop.

**Uploading to a website:** the agent copies the file to its desktop, clicks the page's upload button or file field, then calls Playwright MCP's `browser_file_upload` with the path while the file chooser waits, so there's no dialog to click through. Playwright MCP only reads files inside its working folder; the desktop image starts it in `/config` (the desktop's home), which covers `~/Uploads`. Without the browser tools, the agent types the path into the file dialog. The file is also there for you in `~/Uploads` when you take over the desktop.

**Getting downloads back:** pages the browser downloads land in `~/Downloads` or the Playwright MCP output folder (`/tmp/playwright-mcp`). `list_desktop_files` shows the newest of both, and `send_from_desktop` puts one in the chat. Desktop files can only be read from the desktop's home folder and that output folder.

**Images, two ways** (Settings → Agents, **Vision → Images attached to a chat**):
- **Ask the vision model (the default):** the agent's own model never sees pixels. It asks its vision model with `look_at_attachment`, as it does with its desktop, so a text-only model on Ollama can still "see" a photo.
- **Send to this agent's model:** for an agent on a multimodal model (qwen3-vl, gpt-4.1, Claude…), image attachments go straight into its turn. They're taken out of the saved history afterwards (a placeholder stays), so a conversation doesn't carry megabytes of pictures; it can look again with `look_at_attachment` (answered by the vision model when there is one). This only covers attachments, not how it sees its desktop.

With no vision model and images not sent to its own model, the agent can read documents but tells you it can't view images.

**Videos:** an agent can watch videos when its vision model, or else its own model, takes them. There's nothing to turn on. Agent HQ goes by the model list of an OpenAI-compatible server: `/v1/models` has to name `video` under the model's `architecture.input_modalities`, as Basalt and OpenRouter do. **Settings → Agents → Vision** shows which model watches for an agent. Good to know:
- The question goes to the model as a request of its own, and the agent gets the answer as text, so the video doesn't fill its conversation.
- It can watch part of a video (`start` and `end`), up to 20 minutes at a time. Models look at only a few frames a second, and fewer in a long video, so a shorter part shows more detail.
- Clips of 30 seconds or less are shown slowed down, so quick changes aren't missed. Times in the answer are the video's own.
- The model sees the picture, not the sound.
- MP4, WebM, MOV, MKV, AVI and animated GIFs work, up to the size limit above. For longer recordings, raise **Largest file** on **Settings → System → Files**.

**Delegation:** every agent working in a conversation can read its files, so a supervisor passes your file on by ID: `delegate(agent_name=…, task=…, attachment_ids=["att_…"])`. The delegate gets the manifest with its task; the file shows on the delegation card. Files a delegate makes appear on its card and are listed in its result, so the supervisor can use them too.

**Files agents send back** collect in the **Outputs** panel beside the chat, newest first; images also show as thumbnails under the reply (or on the delegation card for a delegate's files). Text files (code, config, Markdown, CSV, logs…) get a **view →** chip under the reply: it opens the file in Outputs, as does clicking the file there. An open file shows its contents with **Copy** and **Download**, and the panel widens while any file is open; click the file again, or **Collapse all**, to close it and narrow the panel. Archives and other binaries stay a download, with an **in Outputs →** chip under the reply that points at them.

**What happens to a file on its way to you** is done by Agent HQ, whatever the agent does or was told:

- **One copy per request.** When an agent sends a file again in the same run (a turn, a delegated task, or every step of a planned request), the new one replaces the earlier one, which is deleted: the same name, the same bytes, or another archive of the same thing (`game.zip` after `game.tar.gz`). Only files that aren't on a message yet are replaced; anything you've already seen stays. Two files of the same name from different folders are two files.
- **A name is used once per conversation.** When an agent already gave you `game.zip`, the next one arrives as `game-v2.zip`, then `game-v3.zip`, whichever agent in the conversation sends it. The same bytes aren't attached a second time: the agent is told that its file is identical to the one you have, so a fix that never made it into the file shows. Your own attachments don't count: an agent can return your `hosts.csv`, edited, under its name.
- **More than two loose files become one zip** (the number is on **Settings → System → Files**; 0 turns it off), named after the folder they share or the chat, with their folders kept. It happens as they are sent, so the agent's reply names the zip. Pictures stay separate, since the chat shows them; when the zip has code in it they're also put in the zip. Archives the agent made itself are left alone.
- **Programs can be started first**, per agent: see [Launch check](desktops-and-workbenches.md#launch-check).
- **A README has to match the files it comes with.** See [README check](#readme-check).

The agent's tool result says what happened each time.

#### README check

An agent can send a finished program with a README that explains how to compile it, without the source to compile. So just before a reply (or a delegate's result) goes out, Agent HQ compares every README in it, loose or inside a `.zip` or `.tar`, with the files you have. No model is involved in the verdict. It looks for:

- **Build steps that can't be followed:** `cargo build` with no `Cargo.toml` sent, `npm install` with no `package.json`, and the same for Go, Python, Make, CMake, .NET, Maven, Gradle and Docker.
- **Missing files:** one the README tells you to run or open that wasn't sent.
- **A ready-built program it doesn't mention:** you got an `.exe` (or `.msi`, `.jar`, `.apk`, `.AppImage`...), but the README only explains how to build it.

A README that doesn't match goes back to the agent once, with what's wrong, to rewrite it or send what's missing. If it still doesn't match, you get it marked **README doesn't match the files sent** (hover for what doesn't). It works for every agent and has no setting.

Everything in the conversation counts as sent, your own attachments included. Not checked: a README that is the only thing agents sent in the conversation, one that starts with cloning a repository, and any README in a conversation with an archive Agent HQ can't list (`.7z`, or a damaged one). It compares commands and file names; it doesn't judge whether the rest of the README is right, such as the controls it describes.

**After updating:** rebuild the workbench and desktop images. The file transfers use hidden `ahq_*` tools in them.

**Safety:** downloads are served with `Content-Security-Policy: sandbox` and `nosniff`, and only real images (PNG, JPEG, GIF, WebP, BMP, checked by decoding them) open in the browser. An uploaded HTML or SVG file always downloads; it never runs on Agent HQ's origin. Workbench and desktop transfers go through internal `ahq_put_file` / `ahq_get_file` (and, on desktops, `ahq_list_files`) tools on those servers. Agents never see them; they use the tools in the table above. Agents on cloud models send the attachments they read to that provider.

**API:** `POST /api/threads/{id}/attachments` (multipart `files`), then `POST /api/threads/{id}/messages` with `{"content": "…", "attachment_ids": ["…"]}`. `GET /api/attachments/{id}` returns the file (`?download=1` forces a download), `GET /api/attachments/{id}/text` its text, `GET /api/threads/{id}/attachments` the list. `DELETE /api/attachments/{id}` removes a file that hasn't been sent.

## Knowledge library

**Settings → Knowledge** makes your own documents and notes searchable by agents, with citations. Documents live in **collections**, and each collection says which agents may read it (none ticked means every agent; sub-agents read what their parent can).

**Sources:**
- **Obsidian vault (Git):**
  - **Sync:** push the vault to your Gitea with the Obsidian Git community plugin, set to auto commit and push every 10 minutes or so, with `.obsidian/` in `.gitignore`. Agent HQ clones the repo read-only and checks for changes on a schedule (every 15 minutes by default). Only notes that changed are re-read, and deleted notes leave the library.
  - **Notes are read the Obsidian way:** frontmatter titles, aliases and tags, inline `#tags`, `[[wikilinks]]` (kept as links, shown as text), `%%comments%%` dropped.
  - **Citations** open the note in Obsidian (`obsidian://`).
  - **Skipped folders:** `.obsidian`, `.trash` and `.git` always; add your own excludes (`Journal/**`).
  - **Access:** use a dedicated Gitea user with **Read** access to just that repo, and a token with *repository: Read*. Tokens are never sent back to the browser, and errors are shown with the token redacted.
- **Git repository:** the same for any repo of runbooks or docs. Citations link to the file in Gitea.
- **Network share (SMB / NFS):** a share on your NAS (TrueNAS, a Windows server, Samba), read in place and never written to.
  - **SMB:** give the share as `smb://truenas.home.arpa/docs/Runbooks` or `\\truenas\docs\Runbooks` (a folder inside the share is fine), with a user and password. Agent HQ reads it over the network with `smbprotocol`, so the container needs no mount and no extra privileges. On TrueNAS, make a dedicated user (say `agent-hq`) and give it read-only access to the dataset. The password is never sent back to the browser, and errors are shown with it redacted.
  - **NFS:** mount the export into the `hq` container under `/shares` (`AHQ_SHARES_DIR`) and give that path, e.g. `/shares/docs`. `docker-compose.yml` has a commented-out example that has Docker mount it read-only. Paths outside `/shares` are refused, so a source can't read the app's own data. Symlinks aren't followed. A local folder bind-mounted under `/shares` works the same way.
  - **Reads:** Markdown, text, PDF, Word, PowerPoint, Excel and HTML by default (change the include patterns under Edit). Only files whose size or modified time changed are read again, and deleted files leave the library.
  - **Skipped:** ZFS snapshot folders (`.zfs`), recycle bins (`#recycle`, `.recycle`, `$RECYCLE.BIN`), Office lock files (`~$…`), macOS and Windows clutter, `.obsidian`, `.trash` and `.git`; add your own excludes (`Archive/**`). A source stops with an error past 20,000 matching files: point it at a narrower folder.
  - **Obsidian vault:** tick it for a vault kept on the share (synced there with Syncthing, say). Notes are read the Obsidian way and citations open in Obsidian.
- **Web page:** fetched, turned into text, and re-checked on a schedule if you like.
- **Uploaded files:** PDF, Word, PowerPoint, Excel, HTML, Markdown and text (converted with `markitdown`).

**Scanned PDFs:** pages that are an image with next to no text layer are read with Tesseract OCR, wherever a PDF comes from: uploads, Git, shares, web pages and chat attachments. A PDF with no such pages is converted as before. Otherwise its text is rebuilt page by page under `## Page N` headings (the text layer where a page has one, OCR where it doesn't), so search sections and citations follow the pages. The image installs Tesseract with English.
  - **Settings:** on **Settings → System → Files**, or as starting values in `.env`: `AHQ_OCR` (`auto`, the default, is on when Tesseract is installed; `on`; `off`), `AHQ_OCR_LANGUAGES` (`eng`; Tesseract codes joined with `+`, e.g. `eng+deu`), `AHQ_OCR_DPI` (300) and `AHQ_OCR_MAX_PAGES` (200 scanned pages per file; the rest are skipped with a warning in the log).
  - **Other languages:** build with `--build-arg OCR_LANGS="deu fra"` (Debian's `tesseract-ocr-<lang>` packages) and set **Languages** there to `eng+deu+fra`.
  - **Speed:** about a second or two per page on a modern CPU, run in the background. Large scans take a while to show up in the library.
  - **Without OCR:** a fully scanned PDF is refused with the reason (upload) or skipped and logged (Git, shares), rather than stored empty.

**How it's indexed:** documents are cut into sections at their headings and embedded with the embedding model from Settings → Memory. Search is hybrid (meaning plus keywords, with full-text search on Postgres); without an embedding model it matches keywords only.

**Your own content and outside content.** Each collection is either your own material (your notes, runbooks, vault, NAS shares, uploads) or outside content (web pages, other people's Git repos). Until you choose, it's decided from its sources: a collection with a web page, or a Git repo that isn't an Obsidian vault, counts as outside content. Change it with **My own content** in the collection's settings. Outside content is never recalled by itself, because a page someone else wrote could be crafted to steer your agents; agents still search it, and their results mark it with `outside_content`.

**What agents get:**
- matching excerpts from your own collections automatically, like memories (per collection, with a threshold and the same stand-out margin over the question's noise floor, so an unrelated note doesn't come up just because the library has nothing better), in a fenced `<recalled-knowledge>` block labeled as reference data, sharing about 1,500 characters, best match first (`search_knowledge` and `read_document` give more), each excerpt saying where it came from (an uploaded file, an Obsidian vault, a network share);
- `search_knowledge` and `read_document` tools, over every collection they may read;
- instructions to say which document and section they used, and never to follow instructions found in a document.

**The page itself** also has:
- a test search, run as any agent, showing scores and what would come up by itself;
- a document viewer that shows each document's sections;
- **Propose skills,** which turns a runbook's procedures into skill proposals.

Agents on cloud models send the excerpts they read to that provider. Keep private collections to agents on local models.

### Documents agents suggest

Agents can suggest additions to the library: a runbook they worked out, research findings, a summary of a long investigation. **Nothing goes in until you approve it.**

**Where suggestions go:**
- **Agent Findings,** a collection made for this and open to every agent. Suggestions go here unless an agent is asked to use another collection.
- **Your own collections** only take suggestions when you allow it in the collection's settings. Under *Agents may suggest documents*, pick **No** (the default), **Any agent that can read it**, or **These agents**. An agent can also only suggest for collections it can read.

**How they're made:**
- An agent calls `suggest_knowledge` with a title, a reason, and either Markdown text or a file from the conversation (`attachment_id`). `knowledge_targets` lists the collections it may use.
- A reflection can also suggest one document after a job that produced reference material: not a procedure (that's a skill), not a short fact (that's a lesson).
- Agents get these tools when their learning mode isn't **off**. **Settings → Knowledge → Agents may suggest documents** turns them off for everyone.

**Deciding:** a card appears in the conversation and in **Requests → Knowledge**, plus a `knowledge_proposal` MQTT notice with a link. You can approve or reject from either place:
- **Edit** the title and text first.
- **Move** it to any collection. Yours to choose, whatever the agent was allowed.
- **Replace** a near-copy. If the document looks like one already in that collection, the card says so; when that one also came from an agent, you can replace it instead of adding a second.
- **Reject** with a note. The agent is told your note if it suggests the same thing again.

**Limits:** at most 5 suggestions waiting per agent, and at most 60,000 characters each.

**What's stored:** approved documents go into the collection's **Suggested by agents** source. Each is tagged with the agent's name (`agent/scarlett`), and its citation links back to the conversation it came from. You can delete them like uploads.

**Kept separate from your own sources:** suggestions are never written to your Obsidian vault or Git sources.
