# Changelog

What changed in each release of Agent HQ. [Releases](docs/development.md#releases) explains the version numbers, and [Upgrading](docs/deployment.md#upgrading) how to move to a newer one.

## Unreleased

Nothing yet.

## 1.2.0 (2026-12-20)

**Upgrading from 1.1.0** changes the database: one schema revision (0038) that only adds a column, applied at the first start. On Postgres, take a `pg_dump` first, because going back to 1.1.0 means restoring it. The workbench and desktop images change too, so build them as [Upgrading](docs/deployment.md#upgrading) says; each workbench and desktop moves to its new image once it is idle. Settings you have in `.env` keep working, as the starting values of the ones now on **Settings → System**.

- **Agents can watch videos:** an agent whose vision model, or own model, takes video gets `watch_video`, for videos you attach and ones on its workbench or desktop, animated GIFs included. It's detected from the server's model list, and **Settings → Agents → Vision** shows which model watches. See [Videos](docs/memory-and-knowledge.md#file-attachments).
- **Nothing you asked for gets lost:** for every agent that plans, the planner lists each point of your request and which step covers it, and a plan that leaves one out goes back once. The reply says which points aren't met or weren't checked. See [Next actions](docs/agents.md#next-actions-big-requests-worked-one-step-at-a-time).
- **Agents look at what they make:** `look_at_file` lets an agent with a vision model, or whose own model gets images, look at a picture or PDF page on its workbench or desktop. A step that's done when something looks right goes back once if nobody looked.
- **Trying terminal programs with real keys:** a workbench has `try_in_terminal`, which starts a program, presses keys one at a time and shows what each did. It follows your approval rule for `run_shell`. The launch check marks a program worked with keys that nobody has tried, and **Send back to fix** returns it once. A workbench gets it when it moves to the new image. See [Launch check](docs/desktops-and-workbenches.md#launch-check).
- **Settings → System** now has tabs (Status, General, Conversations, Agents, Files, Desktops, Webhooks and MQTT), a search box, and a tip for every setting. It also changes what used to need `.env`: the time zone, file sizes, how long agents wait for you, next actions, recreating after an update, OCR, webhooks, the tool catalog and more. How long you stay signed in is on **Settings → Security**. Changes apply within seconds, without a restart, and each can be reset. The Status tab shows the embedded worker only when it's on or no worker is running, and says what it is. Values in your `.env` keep working as the starting point. See [Settings in the UI and in `.env`](docs/deployment.md#settings-in-the-ui-and-in-env).
- **README check:** a README an agent sends has to match the files that come with it. One that explains how to build a program whose source wasn't sent, tells you to run a file that isn't there, or doesn't mention the ready-built program beside it goes back to the agent once, to rewrite it or send what's missing. If it still doesn't match, it's marked **README doesn't match the files sent**. It works for every agent, with no setting and no model deciding. See [README check](docs/memory-and-knowledge.md#readme-check).
- **Smaller next actions:** for every agent that plans, a next action is now one small piece of work with a check that says when it's done. A plan with steps that don't say goes back to the planner once. A step that turns out too big for one run is split into smaller ones that carry on from what it found and made, instead of starting over whole, and the rest of the plan stays as it was. Steps past a plan's limit join its last step instead of being dropped. See [Next actions](docs/agents.md#next-actions-big-requests-worked-one-step-at-a-time).
- **Larger files:** the file limit can go up to 200 MB, and it now also covers files moving to and from workbenches and desktops, which had a fixed 25 MB of their own. Copying a file over about 3 MB to a workbench or desktop used to fail, and now works.
- **Settings → Agents** explains **Model requests per run**, **Fresh start after** and **Next actions** by how that agent is set, including when a step is split, and warns when **Fresh start after** is too high to ever apply.
- **Fewer needless fallbacks:** an agent could research a job over and over until its requests ran out, or finish it and keep checking, and then its fallback was called in. Now a fresh start begins with the next step the agent chose itself, not the ideas it hadn't tested. It can get its second fresh start for going round in circles again, not only for running out of requests. An agent with a workbench is reminded when it goes a long time without making or changing a file, and any agent is told when it's nearly out of requests before its fallback takes over. Comparisons in Python code no longer count as changing a file. See [Going round in circles](docs/models.md#going-round-in-circles-a-fresh-start-on-the-same-model).
- **Fallback:** a model that runs out of time or output gets one more try before its fallback even at Low or Minimal reasoning, and a step the fallback worked on is no longer done over by the agent's own model.
- **Long thinking:** with **Max output tokens** blank and an Automatic time limit, the deadline allows for the longest reply the model has written lately instead of a fixed 16,384 tokens, which timed out models that think long.
- **Loading tools:** `load_tools` takes a tool's name without its server's prefix when only one tool fits, and says the full name to call. An agent had been told it didn't have `try_in_terminal` and built a tester of its own.
- **Terminal programs:** `try_in_terminal` says when a program's rows come out as a staircase (lines ended with `\n` alone in raw mode, which Windows consoles can hide), and for a program that quits on the last key its picture shows the last screen before it did, not its goodbye.

## 1.1.0 (2026-12-18)

**Upgrading from 1.0.0** changes the database: four schema revisions (0034 to 0037) that only add columns, applied at the first start. On Postgres, take a `pg_dump` first, because going back to 1.0.0 means restoring it. Nothing else needs doing by hand. See [Upgrading](docs/deployment.md#upgrading).

- **Tool servers you add** now ask before any tool the server doesn't mark read-only or suggest a setting for, instead of allowing it. It's a new choice for **Every tool without its own rule** under a server's **Approvals**. Servers you already have keep their settings, and desktops still don't ask before each click.
- **Huddle router:** a huddle can have a model pick which member answers a message that mentions nobody, instead of always the lead. Choose it in the huddle's header; the chat shows who was picked and why, and the lead still answers when the router isn't sure, fails or takes too long. Its model and time limit are on **Settings → System**. Off by default.
- **Reply to one agent in a huddle:** a Reply button on each agent's message sends your next message to that agent, with a quote of what you're answering. Replying to an agent's answer in Telegram or Discord does the same.
- **Telegram and Discord:** replying to any part of a long answer that was split up continues its conversation. Only the last part did before, and a reply to an earlier one started a message to the topic's or channel's own agent.
- **Pages opened:** an answer that involved web pages has a list of them under it, including the ones its delegates read, and marks those the answer doesn't link. Agent HQ keeps the list itself, for every agent.
- **Sources a delegate forgets** are no longer lost: Agent HQ adds the ones a delegated result doesn't list, marked as opened but not listed. Web pages also come back with their publication date when they give one.
- **Traces of Send now** show how long the agent took to react after you pressed it, as well as how long the message had waited.
- **Reports → Live activity** shows which model each agent's tokens went to. The model is named under the agent, and when more than one was used in the window (the fallback took over, or you changed the agent's model) each gets its own row with its requests, tokens, speed and chart.
- **Settings → System** mentions Ollama only when you have an Ollama provider, and the note on setting Ollama's context window is now on the provider's own form. **Cloud window if unknown** is now **Window if unknown**, since it covers every provider except Ollama, local servers included. Saved values are unchanged.
- **Faster first load:** pages other than the chat are loaded when you open them. A tab left open while Agent HQ is updated reloads itself if a page it needs is no longer there.
- **MQTT events** are handed to agents marked as data, not instructions, like webhooks already were. This is for subscriptions that use the standard prompt; your own prompts are unchanged.
- **Ask before tools that change things** is now on MQTT subscriptions too (**Settings → Events**), not only webhooks: work an MQTT message starts asks before any tool not marked read-only, even where your rules say Allow. It's on for new subscriptions and off for the ones you already have.
- **Faster memory and library search:** a question whose words hardly appear in your library no longer makes Postgres read every section, and a search no longer holds up other agents' work on the same worker. The index it needs is made at the first start.
- **Docker socket proxy:** its image is pinned to a fixed version, so it only changes when you update Agent HQ.

## 1.0.0 (2026-12-17)

The first release. The [README](README.md#what-it-can-do) describes each part, with links to its guide. In short:

- **Agents:** created in the web UI with their own instructions, model, tools and worker pool. They delegate to each other, work together in huddles, break big requests into next actions, and can be steered while they work.
- **Standing goals:** a Kanban board per agent with WIP limits and teams. You approve what agents propose and confirm what they say is done.
- **Scheduled and event-driven work:** plain-language or cron schedules, MQTT events and inbound webhooks.
- **Models:** Ollama, OpenAI, Anthropic, any OpenAI-compatible server, and ChatGPT or SuperGrok plans by sign-in, with a fallback model per agent.
- **Tools:** any MCP server, a catalog to install them from, a web reader, an MQTT publisher and homelab tools, with approvals per tool.
- **Desktops and workbenches:** a browser an agent drives and you can take over, and an isolated coding environment with Python, Go and Rust. Programs agents send can be checked to see that they start.
- **Memory and knowledge:** long-term memory, scratch pads, file attachments, and a library of documents, Git repositories, Obsidian vaults and NAS shares, with an optional local embedder.
- **Learning:** skills in the Agent Skills (SKILL.md) format, ratings, corrections and reflections, and evals that test a change before it's applied.
- **Notifications:** Telegram, Discord and MQTT, with decisions and chat from your phone.
- **Operations:** sign-in with 2FA, HTTPS, the sentry, usage reports and budgets, tracing, automatic schema migrations, and automatic deploys behind the test suite.
- **Version:** shown on **Settings → System** and in the API. A build of anything other than a release also names its commit, like `1.0.0+ee1f6e6`.
