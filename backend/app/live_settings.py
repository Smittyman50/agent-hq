"""Settings → System, and the sign-in lengths on Settings → Security: what you can change
without touching .env or restarting anything.

Most are fields of config.Settings that the code reads each time it uses them. A value you
save is kept in the database (SystemSetting KEY) and put on `settings` in every process: at
once where you saved it, within REFRESH seconds in the workers. The environment variable, if
set, is what a setting starts from and goes back to when you reset it. The ones called
"conversations.…" are app/context.py's, kept where they always were. The ones on the Tools
tab belong to the bundled tool servers (web reader, MQTT publisher): app/tool_tokens.py sends
what's saved for them to those servers, which run in containers of their own.

What isn't here has to be known before the database is (its address, Valkey's, the key that
encrypts secrets), belongs to one container (worker names, pools), is only read when a process
starts, or turns a safeguard off (what's masked in traces, what the sentry's log records).

Adding one: a field in config.Settings read at the time of use (not copied at import), and an
Item here with a tip. The page draws itself from TABS.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from sqlmodel import select

from . import config, db
from .config import settings
from .models import SystemSetting

log = logging.getLogger("agent_hq.live_settings")

KEY = "system"
CONV = "conversations."
REFRESH = 5.0
KB, MB, MINUTE, HOUR = 1024, 1024 * 1024, 60, 3600


@dataclass(frozen=True)
class Item:
    key: str                      # the field in config.Settings
    label: str
    help: str
    kind: str = "int"             # int | float | bool | text | secret | choice | several | model
    unit: str = ""
    scale: float = 1              # what's stored = what you type times this (MB -> bytes)
    least: float = 0
    most: float = 1_000_000
    choices: tuple[tuple[str, str], ...] = ()   # (value, label)
    check: Callable[[str], str] | None = None   # text: the value as kept, or ValueError
    none: str = ""                # model: what no choice means


def _zone(v: str) -> str:
    try:
        ZoneInfo(v)
    except Exception:
        raise ValueError("use a name like America/New_York or Europe/Berlin") from None
    return v


def _address(v: str) -> str:
    if v:
        u = urlsplit(v)
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("use a whole address, like https://agent-hq.example.com")
    return v.rstrip("/")


def _required(check: Callable[[str], str]) -> Callable[[str], str]:
    def inner(v: str) -> str:
        if not v:
            raise ValueError("it can't be empty")
        return check(v)
    return inner


def _mqtt_address(v: str) -> str:
    if v:
        u = urlsplit(v)
        if u.scheme not in ("mqtt", "mqtts") or not u.hostname:
            raise ValueError("use an address like mqtt://user:password@broker:1883 (mqtts:// for TLS)")
    return v


def _hosts(v: str) -> str:
    import re

    hosts = [h.strip().lower() for h in v.split(",") if h.strip()]
    for h in hosts:
        if not re.fullmatch(r"[a-z0-9][a-z0-9.\-]*|\[?[0-9a-f:.]+\]?", h):
            raise ValueError(f"{h!r} isn't a host name: use names like wiki.example.com, separated by commas")
    return ",".join(hosts)


def _filters(v: str) -> str:
    """MQTT topic filters, separated by commas: + is a whole level, # the last one."""
    filters = [f.strip() for f in v.split(",") if f.strip()]
    for f in filters:
        levels = f.split("/")
        for n, level in enumerate(levels):
            if ("#" in level and (level != "#" or n != len(levels) - 1)) or ("+" in level and level != "+"):
                raise ValueError(f"{f!r} isn't a topic filter: + stands for one whole level, # for the rest")
    return ",".join(filters)


def _topic(v: str) -> str:
    v = v.strip("/")
    if not v or "+" in v or "#" in v or v.startswith("$"):
        raise ValueError("use one topic without wildcards, like agent-hq/notifications")
    return v


def _networks(v: str) -> str:
    from .webhooks import parse_networks

    if not parse_networks(v):
        raise ValueError("name at least one network, like 192.168.0.0/16")
    return v


def _languages(v: str) -> str:
    import re

    if not re.fullmatch(r"[A-Za-z_]+(?:\+[A-Za-z_]+)*", v):
        raise ValueError("use Tesseract's codes joined with +, like eng+deu")
    return v


@dataclass(frozen=True)
class Group:
    title: str
    hint: str
    items: tuple[Item, ...]
    tool: str = ""                # a bundled tool server's settings: which one (see TOOL_SETTINGS)


# (id, name, groups). "security" is shown on Settings → Security, the others are System's tabs.
TABS: tuple[tuple[str, str, tuple[Group, ...]], ...] = (
    ("general", "General", (
     Group("Time and place", "", (
        Item("timezone", "Time zone",
             "Agents are told the date and time in it, and schedules and budgets go by it. Desktops and lab "
             "tools get it when they're next recreated.",
             "text", check=_zone),
        Item("public_url", "Address of this site",
             "Used for links in notifications. Empty: no links.",
             "text", check=_address),
     )),
     Group("Records", "", (
        Item("audit_keep_days", "Keep the activity records",
             "The record of tool calls and changed settings, which the sentry checks. Older entries can't be "
             "looked up any more.",
             unit="days", least=7, most=3650),
     )),
     Group("Chat channels", "The Telegram and Discord channels on Settings → Notifications.", (
        Item("telegram_api_url", "Telegram Bot API",
             "Change it only for a Bot API server you run yourself. Listeners use the new address within a "
             "few seconds.",
             "text", check=_required(_address)),
        Item("discord_api_url", "Discord API",
             "Change it only if you have a reason to, such as a proxy in front of Discord.",
             "text", check=_required(_address)),
     )),
    )),
    ("conversations", "Conversations", (
     Group("Long conversations", "Each request has to fit the agent's context window. When a conversation outgrows it, older turns are summarised and recent ones kept word for word.", (
        Item("conversations.compaction", "Summarise older turns",
             "Off: a conversation that's too long is sent as it is, and the model refuses it or loses the start.",
             "bool"),
        Item("conversations.trigger_ratio", "Summarise at",
             "How full the window gets first. Lower leaves more room for work, and summarises more often.",
             "float", "% of the window", 0.01, 30, 95),
        Item("conversations.keep_ratio", "Keep word for word",
             "How much of the conversation stays as it was. The rest goes into the summary.",
             "float", "% of the room", 0.01, 10, 80),
        Item("conversations.summary_max_tokens", "Summary length",
             "The most a summary may take. A longer one remembers more, and is sent with every request.",
             unit="tokens", least=200, most=8000),
        Item("conversations.model", "Summary model",
             "A small, fast model is enough for this.",
             "model", none="Each agent's own model"),
        Item("conversations.reserve_tokens", "Room for tools and the reply",
             "Kept free in the window for tool descriptions and what the agent writes back.",
             unit="tokens", most=32_000),
        Item("conversations.cloud_window", "Window if unknown",
             "Used when neither the agent nor its provider says how big the window is. A local server's real one "
             "is often smaller: set that under Model providers.",
             unit="tokens", least=4096, most=4_000_000),
        Item("conversations.local_window", "Ollama window if unknown",
             "The same, for Ollama. Its own default is small: a model only gets more when the server or the "
             "model is set up for it.",
             unit="tokens", least=1024, most=1_048_576),
        Item("conversations.warn_overflow", "Warn when instructions don't fit",
             "Says so in the conversation when an agent's instructions alone are too long for its window.",
             "bool"),
     )),
     Group("Huddles", "", (
        Item("conversations.huddle_agent_turns", "Turns agents may start",
             "How many answers agents can ask of each other, by @mention, after one message of yours. 0: their "
             "mentions start nothing.",
             most=10),
        Item("conversations.huddle_router_model", "Router model",
             "In huddles set to Router, it picks who answers a message that mentions nobody. On a server that "
             "runs one model at a time, keep the lead's own, or the two are swapped for every message.",
             "model", none="The lead's own model"),
        Item("conversations.huddle_router_seconds", "Time for the router",
             "If it takes longer, the lead answers.",
             unit="seconds", least=2, most=60),
     )),
    )),
    ("agents", "Agents", (
     Group("Waiting", "", (
        Item("approval_timeout_minutes", "Wait for your approval",
             "A tool call nobody decides on by then isn't made, and the agent is told so.",
             "float", "minutes", least=0.01, most=1440),
        Item("handoff_timeout", "Wait for you to take over a desktop",
             "When an agent asks you to take over, say to sign in somewhere, it waits this long and then goes on "
             "without you.",
             "float", "minutes", MINUTE, 1, 1440),
        Item("delegate_wait_timeout", "Wait for a delegated task",
             "After this the work goes on in the background, and its result comes as a new message.",
             "float", "minutes", MINUTE, 1, 1440),
     )),
     Group("Keeping on track", "", (
        Item("max_delegation_depth", "Delegation depth",
             "How many times work can be handed on: 4 lets A ask B, who asks C, and so on.",
             least=1, most=10),
        Item("fresh_start", "Fresh start after",
             "Model requests in a row of only looking before an agent starts over on what it found. 0: never. "
             "Agents with a number of their own keep it.",
             unit="requests", most=1000),
        Item("max_attempts", "Tries after a crash",
             "How often a job is started again when its worker dies. After that it's marked failed, so one bad "
             "job can't crash workers for ever.",
             least=1, most=10),
        Item("check_replies", "Check replies against what was read",
             "Before a reply goes out, its claims are compared with the agent's notes and what its tools returned, "
             "and what doesn't match goes back once to be fixed. One more request for each reply that rests on "
             "something the agent read.",
             "bool"),
        Item("tools_on_demand", "Load tools on demand",
             "Each request carries only the tools the agent is likely to use. Off: all of them, every time.",
             "bool"),
     )),
     Group("Next actions", "How bigger requests are broken into steps.", (
        Item("next_actions_enabled", "Plan bigger requests",
             "Off: no agent plans, whatever its own setting.",
             "bool"),
        Item("plan_max_steps", "Steps in one plan",
             "Anything past this joins the last step. More steps keep each one small, but the whole request "
             "takes longer.",
             least=2, most=30),
        Item("plan_max_revisions", "Changes to one plan",
             "How often the rest of a plan may be rewritten when a step doesn't go as expected. 0: it's kept as "
             "it was.",
             most=20),
        Item("plan_max_parallel", "Steps side by side",
             "How many steps that don't depend on each other may run at once. A model with its own limit on its "
             "provider uses that instead.",
             least=1, most=32),
        Item("pad_ttl_hours", "Keep working notes",
             "How long a job's scratch pad and live plan stay after it ends. Raise it if you often come back to "
             "work a day later.",
             "float", "hours", least=1, most=720),
        Item("pad_max_bytes", "Size of working notes",
             "How much one job may write down for itself. When it's full, the agent has to finish with what it "
             "has.",
             unit="KB", scale=KB, least=4, most=1024),
     )),
    )),
    ("files", "Files", (
     Group("Files", "Files are kept in the database, so larger ones make it and its backups grow.", (
        Item("attachment_max_bytes", "Largest file",
             "For files you attach and files agents send, and what can move to and from a workbench or desktop. "
             "A minute of phone video is often 60 MB or more.",
             unit="MB", scale=MB, least=1, most=200),
        Item("attachment_max_files", "Files on one message",
             "The most you can attach at once. Send the rest with another message.",
             least=1, most=100),
        Item("bundle_files", "Loose files before they're zipped",
             "When one piece of work sends more files than this, they come as one zip. 0: never.",
             most=100),
        Item("avatar_max_bytes", "Largest avatar",
             "For the pictures you upload for agents. Animated GIFs are the ones that get big.",
             unit="MB", scale=MB, least=1, most=20),
     )),
     Group("Scanned PDFs", "For the knowledge library and attached files. Files already read aren't read again.", (
        Item("ocr_mode", "Read scanned pages",
             "Scanned pages are pictures of text, so agents can't read or search them until they've been through "
             "OCR. Never is faster, but those pages stay unread.",
             "choice", choices=( ("auto", "When Tesseract is installed"), ("on", "Always"), ("off", "Never"))),
        Item("ocr_languages", "Languages",
             "Tesseract's codes joined with +, like eng+deu. The language has to be in the image.",
             "text", check=_languages),
        Item("ocr_dpi", "Detail",
             "Higher reads small print better, and takes longer. 300 suits most scans.",
             unit="dpi", least=100, most=600),
        Item("ocr_max_pages", "Pages per file",
             "Scanned pages past this are skipped, so one huge scan can't hold up everything behind it.",
             least=1, most=5000),
     )),
    )),
    ("desktops", "Desktops", (
     Group("After an update", "", (
        Item("auto_recreate", "Move to new versions by themselves",
             "Idle workbenches, desktops and tool servers are recreated on the new image. Their files are kept.",
             "bool"),
        Item("auto_recreate_kinds", "What moves by itself",
             "The ones you untick wait until you press Recreate on Settings → Resources.",
             "several", choices=( ("workbench", "Workbenches"), ("package", "Package servers"), ("lab", "Lab tools"), ("desktop", "Desktops"))),
        Item("auto_recreate_desktop_idle", "Desktops: only after idle for",
             "Recreating a desktop closes its browser: sign-ins and files are kept, open tabs aren't.",
             "float", "minutes", MINUTE, 1, 1440),
     )),
     Group("Shared desktops", "One conversation uses a shared desktop at a time.", (
        Item("desktop_lease_wait", "Wait for a turn",
             "How long another conversation waits before it's told the desktop is busy.",
             "float", "minutes", MINUTE, 0, 240),
        Item("desktop_lease_ttl", "Keep a turn",
             "How long a conversation keeps it after its last action.",
             unit="seconds", least=5, most=3600),
     )),
    )),
    ("tools", "Tools", (
     Group("Tool catalog", "", (
        Item("mcp_registry_url", "Registry",
             "Where Browse catalog on Settings → Tool servers looks for servers to add. Change it to use a "
             "registry of your own. Empty turns the catalog off.",
             "text", check=_address),
     )),
     Group("Web reader", "For the web-reader tool server: reading feeds and pages, and web search.", (
        Item("searxng_url", "Search",
             "Your SearXNG, like http://searxng.example.com:8888, with its JSON output on. Agents get the "
             "search_web tool while it's set.",
             "text", check=_address),
        Item("webreader_allow_hosts", "Internal sites agents may read",
             "Host names on your network, separated by commas, like wiki.example.com. Other private addresses "
             "are refused, so a page can't talk an agent into probing your network.",
             "text", check=_hosts),
        Item("webreader_max_chars", "Text per read",
             "How much of a page comes back at a time. Agents read longer pages in parts; more uses more of "
             "their context window.",
             unit="characters", least=1000, most=200_000),
     ), tool="web-reader"),
     Group("MQTT publisher", "For the mqtt-publisher tool server: agents publishing their status and commands.", (
        Item("mqtt_publish_url", "Broker",
             "Where agents publish, like mqtt://user:password@broker:1883 (mqtts:// for TLS). Give it a broker "
             "user of its own that may write only to the topics allowed below. Empty: agents can't publish.",
             "secret", check=_mqtt_address),
        Item("mqtt_publish_allow", "Topics agents may publish to",
             "Topic filters, separated by commas: + matches one level and # the rest, like "
             "agent-hq/agents/#,homelab/cmd/#. Keep them outside your Events subscriptions, or each publish "
             "starts an agent again.",
             "text", check=_filters),
        Item("mqtt_publish_deny", "Never publish to",
             "Filters refused even when they're allowed above. Agent HQ's own notifications belong here.",
             "text", check=_filters),
        Item("mqtt_publish_status_prefix", "Status topics under",
             "Where publish_status keeps each agent's latest state, retained: this, then /<agent>/status.",
             "text", check=_topic),
        Item("mqtt_publish_max_bytes", "Largest message",
             "A bigger payload is refused, and the agent is told the limit.",
             unit="KB", scale=KB, least=1, most=1024),
        Item("mqtt_publish_rate_per_minute", "Messages per minute",
             "For all agents together. Past it, publishing is refused until the minute is up.",
             unit="messages", least=1, most=10_000),
     ), tool="mqtt-publisher"),
    )),
    ("webhooks", "Webhooks and MQTT", (
     Group("MQTT broker", "Agent HQ's own connection, for Events subscriptions and notifications.", (
        Item("mqtt_url", "Broker",
             "Where Agent HQ listens for MQTT events and sends notifications, like "
             "mqtt://user:password@broker:1883 (mqtts:// for TLS). Empty turns MQTT off. A change "
             "reconnects within a few seconds.",
             "secret", check=_mqtt_address),
        Item("mqtt_notify_topic", "Notifications topic",
             "Where notifications go on that broker, unless the MQTT channel on Settings → Notifications names "
             "its own.",
             "text", check=_topic),
     )),
     Group("Who may call", "", (
        Item("webhook_networks", "Accept webhooks from",
             "Networks, separated by commas, for webhooks that don't name their own.",
             "text", check=_networks),
        Item("webhook_rate_per_minute", "Requests per minute",
             "What a new webhook starts with; each can have its own. Requests over it are refused. 0: no limit.",
             most=100_000),
        Item("webhook_max_body", "Largest webhook",
             "A bigger request is refused, and logged as too large.",
             unit="KB", scale=KB, least=1, most=25 * 1024),
        Item("webhook_dedupe_seconds", "Ignore repeats for",
             "Senders often retry. A delivery with an ID already seen in this time is answered but starts no "
             "work.",
             unit="hours", scale=HOUR, least=1, most=720),
     )),
     Group("What an agent gets", "The rest is cut. More detail uses more of the agent's context window.", (
        Item("webhook_max_payload", "Text from a webhook",
             "How much of a request goes into the agent's prompt.",
             unit="characters", least=500, most=200_000),
        Item("mqtt_max_payload", "Text from MQTT",
             "How much of a message goes into the agent's prompt.",
             unit="characters", least=500, most=200_000),
     )),
     Group("Delivery log", "On each webhook, under Settings → Events.", (
        Item("webhook_keep_days", "Keep deliveries for",
             "Older ones are removed every hour.",
             "float", "days", least=1, most=365),
        Item("webhook_keep_deliveries", "Keep per webhook",
             "Only the newest ones are kept, even when they're younger than the days above.",
             least=10, most=10_000),
     )),
    )),
    ("security", "Security", (
     Group("Sign out browsers", "", (
        Item("session_idle_days", "After no use for",
             "A browser that hasn't used Agent HQ for this long has to sign in again.",
             "float", "days", least=0.05, most=365),
        Item("session_max_days", "In any case after",
             "However much it's used, a browser has to sign in again after this.",
             "float", "days", least=0.05, most=365),
     )),
    )),
)
ITEMS: dict[str, Item] = {i.key: i for _, _, groups in TABS for g in groups for i in g.items}

# What the bundled tool servers are sent (app/tool_tokens.py): their environment variable for each
# setting of their group. A server takes these over its own environment until they're reset.
TOOL_SETTINGS: dict[str, dict[str, str]] = {
    "web-reader": {"SEARXNG_URL": "searxng_url", "WEBREADER_ALLOW_HOSTS": "webreader_allow_hosts",
                   "WEBREADER_MAX_CHARS": "webreader_max_chars"},
    "mqtt-publisher": {"MQTT_PUBLISH_URL": "mqtt_publish_url", "MQTT_PUBLISH_ALLOW": "mqtt_publish_allow",
                       "MQTT_PUBLISH_DENY": "mqtt_publish_deny", "MQTT_PUBLISH_STATUS_PREFIX": "mqtt_publish_status_prefix",
                       "MQTT_PUBLISH_MAX_BYTES": "mqtt_publish_max_bytes",
                       "MQTT_PUBLISH_RATE_PER_MINUTE": "mqtt_publish_rate_per_minute"},
}
TOOL_FIELDS = {key for keys in TOOL_SETTINGS.values() for key in keys.values()}

# A secret is an address with a password in it: shown with the password masked, and kept
# encrypted (AHQ_SECRET_KEY). Saved with the mask still in it, the password stays as it was.
MASK = "••••••"


def _password(url: str) -> str | None:
    """The password part of an address, as written in it (None when there's none)."""
    netloc = urlsplit(url).netloc
    if "@" not in netloc:
        return None
    userinfo = netloc.rsplit("@", 1)[0]
    return userinfo.split(":", 1)[1] if ":" in userinfo else None


def _masked(url: str) -> str:
    if _password(url) is None:
        return url
    u = urlsplit(url)
    userinfo, host = u.netloc.rsplit("@", 1)
    return urlunsplit(u._replace(netloc=f"{userinfo.split(':', 1)[0]}:{MASK}@{host}"))


def _plain(i: Item, stored: Any) -> Any:
    """A saved value as the code uses it: a secret unsealed."""
    if i.kind != "secret" or not stored:
        return stored
    from .webhooks import unseal

    try:
        return unseal(stored)
    except Exception as e:  # AHQ_SECRET_KEY changed or missing: as if it weren't set
        log.warning("can't read the saved %s: %s", i.key, e)
        return ""


def _now(i: Item) -> Any:
    """What's in effect for a setting: saved, else what it starts from."""
    saved = _saved()
    return _plain(i, saved[i.key]) if i.key in saved else getattr(config.Settings(), i.key)


def tool_values(kind: str) -> dict[str, str]:
    """What a bundled tool server is sent: the settings saved for it, as text."""
    saved = _saved()
    return {env: str(_plain(ITEMS[key], saved[key])) for env, key in TOOL_SETTINGS.get(kind, {}).items() if key in saved}


def _kept(i: Item, value: Any) -> Any:
    """What you typed (or ticked) as the setting's value, or ValueError."""
    if i.kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("on or off")
        return value
    if i.kind in ("int", "float"):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("a number is needed")
        if not i.least <= value <= i.most:
            raise ValueError(f"from {i.least:g} to {i.most:g}{' ' + i.unit if i.unit else ''}")
        if i.kind == "int" and i.scale == 1 and value != int(value):
            raise ValueError("a whole number is needed")
        return int(round(value * i.scale)) if i.kind == "int" else float(value * i.scale)
    if i.kind == "model":
        pid, model = (value.get("provider_id"), value.get("model")) if isinstance(value, dict) else (0, 0)
        if not (pid is None or isinstance(pid, str)) or not isinstance(model, str):
            raise ValueError("choose a model")
        if pid and not model.strip():
            raise ValueError("choose a model for that provider")
        return {"provider_id": pid or None, "model": model.strip()}
    if i.kind == "secret":
        from .webhooks import seal

        if not isinstance(value, str):
            raise ValueError("text is needed")
        value = value.strip()
        if MASK in value:
            old = _password(_now(i))
            if old is None:
                raise ValueError("type the password in full")
            value = value.replace(MASK, old, 1)
        return seal(i.check(value) if i.check else value)
    if i.kind == "several":
        known = [v for v, _ in i.choices]
        if not isinstance(value, list) or any(v not in known for v in value):
            raise ValueError("choose from the list")
        return ",".join(v for v in known if v in value)
    if not isinstance(value, str):
        raise ValueError("text is needed")
    value = value.strip()
    if i.kind == "choice":
        if value not in [v for v, _ in i.choices]:
            raise ValueError("choose from the list")
        return value
    return i.check(value) if i.check else value


def _typed(i: Item, value: Any) -> Any:
    """A setting's value as the page shows it."""
    if i.kind in ("int", "float"):
        shown = round(value / i.scale, 3)
        return int(shown) if shown == int(shown) else shown
    if i.kind == "several":
        return [v.strip() for v in (value or "").split(",") if v.strip()]
    if i.kind == "secret":
        return _masked(value or "")
    return value


def _saved() -> dict[str, Any]:
    with db.session() as s:
        row = s.get(SystemSetting, KEY)
    return dict(row.value or {}) if row else {}


_applied: dict[str, Any] = {}


def apply(values: dict[str, Any]) -> None:
    """Put the saved values on `settings`, and the starting value back where one was reset."""
    values = {k: v for k, v in values.items() if k in ITEMS and not k.startswith(CONV)}
    if gone := set(_applied) - set(values):
        start = config.Settings()
        for k in gone:
            setattr(settings, k, getattr(start, k))
            del _applied[k]
    for k, v in values.items():
        if k not in _applied or _applied[k] != v:
            setattr(settings, k, _plain(ITEMS[k], v))
            _applied[k] = v


def refresh() -> None:
    apply(_saved())


async def loop() -> None:
    """Pick up what was saved in another process."""
    while True:
        try:
            await asyncio.to_thread(refresh)
        except Exception as e:  # the database is away: what's in effect stays
            log.warning("couldn't read the saved limits: %s", e)
        await asyncio.sleep(REFRESH)


def _conversations(i: Item, cfg: dict[str, Any]) -> Any:
    """A conversation setting's value in context.get_settings(); a model has two fields there."""
    name = i.key.removeprefix(CONV)
    if i.kind == "model":
        return {"provider_id": cfg[f"{name.removesuffix('model')}provider_id"], "model": cfg[name]}
    return cfg[name]


def describe() -> list[dict[str, Any]]:
    """Every setting by tab, for the page: what's in effect, and what a reset goes back to."""
    from . import context
    from .models import ModelProvider, ProviderKind

    saved, start, conv = _saved(), config.Settings(), context.get_settings()
    with db.session() as s:
        ollama = s.exec(select(ModelProvider.id).where(ModelProvider.kind == ProviderKind.ollama)).first() is not None

    def row(i: Item) -> dict[str, Any]:
        if i.key.startswith(CONV):
            value, default = _conversations(i, conv), _conversations(i, context.DEFAULTS)
            changed = value != default
        else:
            default = getattr(start, i.key)
            value, changed = (_plain(i, saved[i.key]), True) if i.key in saved else (default, False)
        tip = i.help + (" The password shows as dots: leave them to keep it." if i.kind == "secret" else "")
        return {"key": i.key, "label": i.label, "help": tip, "kind": i.kind, "unit": i.unit, "min": i.least, "max": i.most,
                "choices": [{"value": v, "label": t} for v, t in i.choices], "none": i.none,
                "value": _typed(i, value), "default": _typed(i, default), "changed": changed}

    return [{"id": tab, "name": name, "groups": [
        {"title": g.title, "hint": " ".join(h for h in (g.hint, _tool_note(g.tool)) if h),
         "items": [row(i) for i in g.items if ollama or i.key != f"{CONV}local_window"]}
        for g in groups]} for tab, name, groups in TABS]


def _tool_note(kind: str) -> str:
    """For a tool server's group: whether what's here reaches a server, from app/tool_tokens.py."""
    if not kind:
        return ""
    from . import tool_tokens
    from .models import ToolServer

    with db.session() as s:
        live = {t.id for t in s.exec(select(ToolServer).where(ToolServer.enabled == True)).all()}  # noqa: E712
    seen = [v for k, v in tool_tokens.get_config_state().items() if k in live and v.get("kind") == kind]
    if not seen:
        return (f"No {kind} server is registered under Settings → Tool servers yet, so these aren't in use. "
                "Until one is, its container keeps what .env gives it.")
    if bad := [v for v in seen if v.get("status") == "error"]:
        return f"{bad[0].get('name', kind)}: {bad[0].get('message', 'not sent')}"
    return f"Changes reach {', '.join(sorted(v.get('name', kind) for v in seen))} within a few seconds."


def save(changes: dict[str, Any]) -> None:
    """Save some of them; None resets one. All or nothing: ValueError names what's wrong."""
    from . import context

    done: dict[str, Any] = {}
    conv: dict[str, Any] = {}
    for k, v in changes.items():
        i = ITEMS.get(k)
        if i is None:
            raise ValueError(f"there's no setting {k!r} here")
        try:
            kept = None if v is None else _kept(i, v)
        except ValueError as e:
            raise ValueError(f"{i.label}: {e}") from None
        if not k.startswith(CONV):
            done[k] = kept
            continue
        kept = _conversations(i, context.DEFAULTS) if v is None else kept
        name = k.removeprefix(CONV)
        conv |= ({f"{name.removesuffix('model')}provider_id": kept["provider_id"], name: kept["model"]} if i.kind == "model"
                 else {name: kept})
    if conv:
        context.save_settings(conv)
    if done:
        with db.session() as s:
            row = s.get(SystemSetting, KEY) or SystemSetting(key=KEY)
            values = {**(row.value or {}), **done}
            row.value = {k: v for k, v in values.items() if v is not None}
            s.add(row)
            s.commit()
        refresh()
        if TOOL_FIELDS & set(done):
            from . import tool_tokens

            tool_tokens.wake()  # send them to the tool servers now, not at the next look
