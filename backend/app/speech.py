"""Speech: talk to agents and hear their replies, on this server's CPU.

Settings -> Voice deploys Speaches (MIT), an OpenAI-style speech server, as a container Agent
HQ manages through the Docker API, like the local embedder (app/embedder.py). It listens with
faster-whisper and speaks with Kokoro.

* **Deploy** pulls the image, creates the container `ahq-speech` (on the network hq shares, as
  `speech`) and downloads the two models into the volume `ahq-speech-models`.
* **Looked after:** hq looks at it every AHQ_SPEECH_CHECK_INTERVAL seconds. A missing container
  is made again, a stopped one started, one on old settings recreated, a missing model
  downloaded, and one that fails three looks in a row restarted.
* **The check** is a real round trip: speak a sentence, transcribe it, compare the words. It
  runs when the container has just started, on Check now and after a deploy. The looks in
  between only ask whether it's up and has its models, so it doesn't use CPU all day.
* **Remove** removes the container (and the downloaded models, if you ask).

Agents know nothing about any of this. Recordings are transcribed and dropped; no audio is kept.

`python -m app.speech check` runs the round trip from the command line (the deploy script does).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlmodel import select

from . import db, resources
from .config import settings
from .models import AgentDef, SystemSetting

log = logging.getLogger("agent_hq.speech")

CONFIG_KEY = "speech"           # SystemSetting: what you asked for
STATE_KEY = "speech_state"      # SystemSetting: how it's doing
CONTAINER = "ahq-speech"
HOST = "speech"
VOLUME = "ahq-speech-models"
LABEL = "agent-hq.service"
IMAGE = "ghcr.io/speaches-ai/speaches:0.9.0-rc.3-cpu"   # x86 and ARM

# The full-size model: on CPUs without AVX the int8 one takes more than twice as long.
SPEAK_MODEL = "speaches-ai/Kokoro-82M-v1.0-ONNX"
LISTEN_MODELS: dict[str, str] = {
    "Systran/faster-whisper-base.en": "Fast (English)",
    "Systran/faster-whisper-small.en": "More accurate (English)",
    "Systran/faster-whisper-base": "Fast (any language)",
    "Systran/faster-whisper-small": "More accurate (any language)",
}
DEFAULT_VOICE = "af_heart"

SPEC_VERSION = 1
STARTUP_GRACE = 300       # seconds a new container may take to answer (its models come after)
DOWNLOAD_TIMEOUT = 1800
RESTART_AFTER = 3
FAST_INTERVAL = 5.0
BUSY = ("pulling", "starting")

MAX_AUDIO = 25 * 1024 * 1024
MAX_SAY = 1000            # characters in one request to speak
BRIEF = 600               # characters of a long reply that are read, when only its start is wanted
PART = 280                # the most characters in one part of a reply
# (fill to, no more than) for the first parts of a reply; the rest go by the last. Each part is
# made while the one before it plays, so none may be much longer than that one: after a first part
# of a few words, a full-size second one leaves seconds of silence.
SIZES = ((40, 120), (80, 160), (130, 220), (200, PART))
PROBE = "The lab network is up and every switch answers."

CONFIG_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "listen_model": "Systran/faster-whisper-base.en",
    "voice": DEFAULT_VOICE,   # for agents without one of their own
    "listen_on": "",          # the speech server that listens ("" = this one), and with which model
    "listen_with": "",
    "live_on": "",            # the speech server that gives the text while you talk ("" = off), and with
    "live_with": "",          # which model (app/live_listening.py)
    "voice_model": "",        # which of a speech server's models speaks it ("" = the voice's own)
    "cpus": 4,
    "memory_gb": 3,
}
STATE_DEFAULTS: dict[str, Any] = {
    "status": "off",          # off | pulling | starting | ready | unhealthy | error
    "message": "",
    "error": None,
    "image": None,
    "started_at": None,
    "checked_at": None,
    "ok_at": None,            # the last round trip that worked
    "speak_ms": None,         # speaking PROBE, in ms
    "listen_ms": None,        # transcribing it, in ms
    "voices": [],             # [{id, name, language, gender}]
    "failures": 0,
    "log_tail": "",
}


class SpeechError(RuntimeError):
    """What went wrong, in words for the page."""


def now() -> datetime:
    return datetime.now(timezone.utc)


def utc(t: datetime | None) -> str | None:
    """A stored time for the page (SQLite hands them back without their zone)."""
    return t.replace(tzinfo=t.tzinfo or timezone.utc).isoformat() if t else None


def _iso(t: float | None) -> str | None:
    return datetime.fromtimestamp(t, timezone.utc).isoformat() if t else None


# --------------------------------------------------------------------------- settings


def _load(key: str, defaults: dict[str, Any]) -> dict[str, Any]:
    with db.session() as s:
        row = s.get(SystemSetting, key)
    return {**defaults, **(row.value if row else {})}


def _save(key: str, defaults: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    merged = {**_load(key, defaults), **{k: v for k, v in values.items() if k in defaults}}
    with db.session() as s:
        row = s.get(SystemSetting, key) or SystemSetting(key=key)
        row.value = merged
        s.add(row)
        s.commit()
    return merged


def get_config() -> dict[str, Any]:
    return _load(CONFIG_KEY, CONFIG_DEFAULTS)


def save_config(**values: Any) -> dict[str, Any]:
    return _save(CONFIG_KEY, CONFIG_DEFAULTS, values)


def get_state() -> dict[str, Any]:
    return _load(STATE_KEY, STATE_DEFAULTS)


def set_state(**values: Any) -> dict[str, Any]:
    return _save(STATE_KEY, STATE_DEFAULTS, values)


def check_config(listen_model: str, cpus: float, memory_gb: float) -> str | None:
    """What's wrong with these settings, or None."""
    if listen_model not in LISTEN_MODELS:
        return "the listening model must be one of: " + ", ".join(LISTEN_MODELS)
    if not 0.5 <= float(cpus) <= 64:
        return "CPUs must be between 0.5 and 64"
    if not 2 <= float(memory_gb) <= 64:
        return "memory must be between 2 and 64 GB"
    return None


# --------------------------------------------------------------------------- the container


def base_url() -> str:
    return settings.speech_url


def image() -> str:
    return settings.speech_image or IMAGE


def spec_hash(cfg: dict[str, Any]) -> str:
    """Changes when anything the container is made from changes (then it's recreated)."""
    key = json.dumps([SPEC_VERSION, image(), float(cfg["cpus"]), float(cfg["memory_gb"]),
                      settings.resource_network, settings.speech_proxy], sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def spec(cfg: dict[str, Any]) -> dict:
    net, labels, proxy = settings.resource_network, {LABEL: "speech"}, settings.speech_proxy
    threads = max(1, int(float(cfg["cpus"])))
    return {
        "Image": image(),
        "Env": ["LOG_LEVEL=info",                 # its default, debug, is very chatty
                "ENABLE_UI=false",
                "STT_MODEL_TTL=-1", "TTS_MODEL_TTL=-1",   # stay loaded: loading takes seconds
                "WHISPER__COMPUTE_TYPE=int8",
                # Threads to match the CPU limit, not the host's cores (see embedder.spec).
                f"WHISPER__CPU_THREADS={threads}", f"OMP_NUM_THREADS={threads}",
                *([f"{k}={proxy}" for k in ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")]
                  + ["NO_PROXY=localhost,127.0.0.1", "no_proxy=localhost,127.0.0.1"] if proxy else [])],
        "Labels": {**labels, "agent-hq.spec": spec_hash(cfg)},
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped"},
            "Mounts": [{"Type": "volume", "Source": VOLUME, "Target": "/home/ubuntu/.cache/huggingface/hub",
                        "VolumeOptions": {"Labels": labels}}],
            "NetworkMode": net,
            "NanoCpus": int(float(cfg["cpus"]) * 1e9),
            "Memory": int(float(cfg["memory_gb"]) * 1024 ** 3),
            "SecurityOpt": ["no-new-privileges:true"],
        },
        "NetworkingConfig": {"EndpointsConfig": {net: {"Aliases": [HOST]}}},
    }


# --------------------------------------------------------------------------- talking to it


def client(timeout: float = 60) -> httpx.AsyncClient:
    """How Agent HQ talks to the speech server."""
    return httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=5))


def _why(r: httpx.Response) -> str:
    try:
        detail = r.json().get("detail")
    except (ValueError, AttributeError):
        detail = None
    return str(detail or r.text or "no reason given")[:300]


async def _call(method: str, path: str, timeout: float = 60, **kw: Any) -> httpx.Response:
    try:
        async with client(timeout) as c:
            return await c.request(method, f"{base_url()}{path}", **kw)
    except httpx.TimeoutException as e:
        raise SpeechError(f"the speech server didn't answer within {timeout:g} seconds") from e
    except httpx.HTTPError as e:
        raise SpeechError(f"can't reach the speech server at {base_url()}: {e.__class__.__name__}") from e


async def _models() -> dict[str, dict]:
    """The models it has, by ID. SpeechError while it isn't up."""
    r = await _call("GET", "/health", 10)
    if r.status_code != 200:
        raise SpeechError(f"not ready yet (health answered {r.status_code})")
    r = await _call("GET", "/v1/models", 20)
    if r.status_code != 200:
        raise SpeechError(f"it can't list its models ({r.status_code}): {_why(r)}")
    try:
        return {m["id"]: m for m in r.json()["data"]}
    except (ValueError, KeyError, TypeError) as e:
        raise SpeechError("its list of models isn't readable") from e


def _voices(models: dict[str, dict]) -> list[dict[str, str]]:
    return [{"id": v["id"], "name": v["id"].split("_", 1)[-1].replace("_", " ").title(),
             "language": v.get("language") or "", "gender": v.get("gender") or ""}
            for v in (models.get(SPEAK_MODEL) or {}).get("voices") or [] if v.get("id")]


def is_up() -> bool:
    """The speech service is on and has been working."""
    return bool(get_config()["enabled"]) and get_state()["status"] in ("ready", "unhealthy")


def has_voice(voice: str) -> bool:
    have = [v["id"] for v in get_state()["voices"]]
    return ":" not in voice and (voice in have or not have)


def stock_voice(wanted: str | None = None) -> str:
    """This voice if the service has it, else the default one (if that's one of its own), else
    another of its voices. Voices of speech servers are app/speech_servers.py's."""
    for v in (wanted, get_config()["voice"], DEFAULT_VOICE):
        if v and has_voice(v):
            return v
    return get_state()["voices"][0]["id"]


async def say(text: str, voice: str | None = None, fmt: str = "mp3") -> bytes:
    """Text as audio."""
    text = text.strip()[:MAX_SAY]
    if not text:
        raise SpeechError("there's nothing to say")
    r = await _call("POST", "/v1/audio/speech", 120, json={
        "model": SPEAK_MODEL, "voice": stock_voice(voice), "input": text, "response_format": fmt})
    if r.status_code != 200:
        raise SpeechError(f"it couldn't speak ({r.status_code}): {_why(r)}")
    if len(r.content) < 200:  # it answers 200 with nothing in it for, say, a voice it doesn't know
        raise SpeechError("it answered without any sound")
    return r.content


async def _heard_nothing(files: dict) -> bool:
    """Whether voice detection finds no speech. Whisper makes words up for silence ("you.",
    "Okay."), so that's asked first. A server without it counts as having heard something."""
    r = await _call("POST", "/v1/audio/speech/timestamps", 60, files=files)
    if r.status_code != 200:
        return False
    try:
        return r.json() == []
    except ValueError:
        return False


async def transcribe(data: bytes, name: str = "speech.webm", mime: str = "audio/webm", hint: str = "") -> str:
    """What was said ('' when nothing was). `hint`: names to spell right."""
    files = {"file": (name, data, mime)}
    if await _heard_nothing(files):
        return ""
    form = {"model": get_config()["listen_model"], "response_format": "json"}
    if hint:
        form["prompt"] = hint
    r = await _call("POST", "/v1/audio/transcriptions", 180, data=form, files=files)
    if r.status_code == 415:
        raise SpeechError("the recording isn't in a format it can read")
    if r.status_code != 200:
        raise SpeechError(f"it couldn't transcribe the recording ({r.status_code}): {_why(r)}")
    try:
        return str(r.json()["text"]).strip()
    except (ValueError, KeyError, TypeError) as e:
        raise SpeechError("its answer isn't a transcript") from e


def names_hint() -> str:
    """Your agents' names, as a sentence Whisper takes its spelling from."""
    with db.session() as s:
        names = s.exec(select(AgentDef.name).where(AgentDef.enabled == True,  # noqa: E712
                                                   AgentDef.is_subagent == False).order_by(AgentDef.name)).all()  # noqa: E712
    return ", ".join(names)[:600] + "." if names else ""


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+", text.lower()))


async def check() -> dict[str, Any]:
    """Speak a sentence, transcribe it, compare. Returns {speak_ms, listen_ms}."""
    started = time.monotonic()
    audio = await say(PROBE, None, "wav")
    spoken = time.monotonic()
    heard = await transcribe(audio, "probe.wav", "audio/wav")
    done = time.monotonic()
    want = _words(PROBE)
    if len(want & _words(heard)) < 0.6 * len(want):
        raise SpeechError(f"it said {PROBE!r} but heard {heard[:200]!r}")
    return {"speak_ms": round((spoken - started) * 1000), "listen_ms": round((done - spoken) * 1000)}


# --------------------------------------------------------------------------- what to say

_FENCE = re.compile(r"^[ \t]*(```|~~~).*?(?:^[ \t]*\1[^\n]*$|\Z)", re.M | re.S)
_TABLE = re.compile(r"(?:^[ \t]*\|.*\|[ \t]*(?:\n|\Z)){2,}", re.M)
_SOURCES = re.compile(r"^[ \t]*(?:#+[ \t]*)?(?:\*\*|__)?(?:sources|references)(?:\*\*|__)?:?(?:\*\*|__)?[ \t]*$.*",
                      re.M | re.S | re.I)
_SYMBOLS = re.compile("[\U0001F000-\U0001FAFF\u2190-\u21FF\u2300-\u27BF\u2B00-\u2BFF\uFE0F\u200D]")
_ENDS = re.compile(r"[.!?:;,…]$")


def speakable(markdown: str) -> str:
    """A reply as it should sound: no code, tables, addresses or markup, one line per paragraph."""
    t = (markdown or "").replace("\r\n", "\n")
    t = _FENCE.sub("\n\nThe code is in the chat.\n\n", t)
    t = _TABLE.sub("\n\nThe table is in the chat.\n\n", t)
    cut = _SOURCES.search(t)
    if cut and t[:cut.start()].strip():
        t = t[:cut.start()]
    # Bounded, and never past another bracket: agents relay text from anywhere, and a long run
    # of brackets would otherwise take time that grows with its square.
    t = re.sub(r"!\[[^\[\]\n]{0,500}\]\([^()\n]{0,2000}\)", "", t)
    t = re.sub(r"\[([^\[\]\n]{1,500})\]\((?:[^()\s]|\([^()\s]{0,200}\)){1,2000}(?:\s+\"[^\"\n]{0,500}\")?\)", r"\1", t)
    t = re.sub(r"<?https?://([^\s/<>)]+)[^\s<>)]*>?", lambda m: m.group(1).removeprefix("www."), t)
    t = re.sub(r"</?[A-Za-z][^<>\n]{0,500}>", "", t)
    t = re.sub(r"(?<![\w@.])@(?=[A-Za-z])", "", t)  # "@Scarlett, can you check?"
    out: list[str] = []
    for line in t.split("\n"):
        line = line.strip()
        if not line or re.fullmatch(r"([-*_])(?:\s*\1){2,}", line):
            continue
        line = re.sub(r"^(?:>\s*)+", "", line)
        line = re.sub(r"^#{1,6}\s+", "", line)
        line = re.sub(r"^[-*+•]\s+(?:\[[ xX]\]\s+)?", "", line)
        line = re.sub(r"^(\d+)[.)]\s+", r"\1: ", line)
        line = re.sub(r"(\*\*|__|~~|`+)", "", line)
        line = re.sub(r"(?<![\w*])\*(?=\S)([^*\n]+)\*(?!\w)", r"\1", line)
        line = re.sub(r"(?<!\w)_(?=\S)([^_\n]+)_(?!\w)", r"\1", line)
        line = " ".join(_SYMBOLS.sub(" ", line).split())
        if re.search(r"\w", line):
            out.append(line if _ENDS.search(line) else line + ".")
    kept: list[str] = []
    for line in out:  # three code blocks in a row are said once
        if not (kept and kept[-1] == line):
            kept.append(line)
    return "\n".join(kept)


def _sentences(line: str) -> list[str]:
    out = []
    for s in re.split(r"(?<=[.!?…])\s+(?=[\"'“(]?[A-Z0-9])", line):
        while len(s) > PART:  # a very long one: break it at a comma or a space
            at = max(s.rfind(", ", 60, PART), s.rfind("; ", 60, PART))
            at = at + 1 if at > 0 else s.rfind(" ", 60, PART)
            at = at if at > 0 else PART
            out.append(s[:at].strip())
            s = s[at:].strip()
        if s:
            out.append(s)
    return out


def parts(markdown: str, brief: bool = False) -> list[str]:
    """A reply as pieces to speak one after another, short at first so sound starts early.
    brief: only the start of a long reply, then where the rest is."""
    sentences = [s for line in speakable(markdown).split("\n") if line for s in _sentences(line)]
    if brief and sum(map(len, sentences)) > BRIEF * 1.25:
        kept, n = [], 0
        for s in sentences:
            if kept and n + len(s) > BRIEF:
                break
            kept.append(s)
            n += len(s)
        sentences = [*kept, "The rest is in the chat."]
    out: list[str] = []
    todo = sentences[::-1]
    while todo:
        s = todo.pop()
        fill, most = SIZES[min(max(len(out) - 1, 0), len(SIZES) - 1)]
        if out and len(out[-1]) < fill and len(out[-1]) + 1 + len(s) <= most:
            out[-1] += " " + s
            continue
        most = SIZES[min(len(out), len(SIZES) - 1)][1]
        at = s.rfind(", ", 20, most) if len(s) > most else -1
        if at > 0:  # a long sentence early on: its first clause goes ahead
            todo.append(s[at + 2:])
            s = s[:at + 1]
        out.append(s)
    return out


# --------------------------------------------------------------------------- looking after it

_lock = asyncio.Lock()
_tasks: set[asyncio.Task] = set()
_wake: asyncio.Event | None = None


def _background(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def wake() -> None:
    if _wake is not None:
        _wake.set()


async def ensure(d: resources.Docker | None = None, *, full: bool = False) -> dict[str, Any]:
    """One look: deploy, start, recreate or restart as needed. full: with the round trip even
    if it's been working. Does nothing while another look is under way (e.g. a download)."""
    if _lock.locked():
        return get_state()
    async with _lock:
        return await _ensure(d or resources.docker(), full)


async def _create(d: resources.Docker, cfg: dict[str, Any], *, replace: bool) -> dict[str, Any]:
    if replace:
        await d.remove(CONTAINER)
    await d.create(CONTAINER, spec(cfg))
    await d.start(CONTAINER)
    return set_state(status="starting", message="Starting.", error=None, image=image(),
                     started_at=time.time(), failures=0, log_tail="")


async def _ensure(d: resources.Docker, full: bool) -> dict[str, Any]:
    cfg = get_config()
    if not cfg["enabled"]:
        try:  # nothing left behind by a deploy that was still going when you removed it
            if d.enabled and await d.inspect(CONTAINER):
                await d.remove(CONTAINER)
        except resources.DockerError as e:
            log.warning("speech: couldn't remove its container: %s", e)
        return get_state()
    if not d.enabled:
        return set_state(status="error", message="", error="Agent HQ has no Docker access, so it can't run the "
                         "built-in speech server (start docker-proxy and set AHQ_DOCKER_URL)")
    try:
        if not await d.image_exists(image()):
            set_state(status="pulling", message=f"Downloading {image()}…", error=None, image=image())
            await d.pull(image())
            if not get_config()["enabled"]:
                return get_state()
        info = await d.inspect(CONTAINER)
        if info is None:
            return await _create(d, cfg, replace=False)
        labels = (info.get("Config") or {}).get("Labels") or info.get("Labels") or {}
        if labels.get("agent-hq.spec") != spec_hash(cfg):
            log.info("recreating the built-in speech server: its image or settings changed")
            return await _create(d, cfg, replace=True)
        if (info.get("State") or {}).get("Status") not in ("running", "restarting"):
            await d.start(CONTAINER)
            return set_state(status="starting", message="Starting it again (it had stopped).",
                             started_at=time.time(), failures=0)
    except resources.DockerError as e:
        log.warning("speech: %s", e)
        return set_state(status="error", error=str(e), message="")
    return await _look(d, info, cfg, full)


async def _look(d: resources.Docker, info: dict, cfg: dict[str, Any], full: bool) -> dict[str, Any]:
    st = get_state()
    try:
        models = await _models()
        for model, what in ((cfg["listen_model"], "listening"), (SPEAK_MODEL, "speaking")):
            if model in models:
                continue
            set_state(status="starting", error=None, message=f"Downloading the {what} model ({model})…")
            r = await _call("POST", f"/v1/models/{model}", DOWNLOAD_TIMEOUT)
            if r.status_code >= 400:
                raise SpeechError(f"it couldn't download the {what} model {model} ({r.status_code}): {_why(r)}. "
                                  "Check that its container can reach huggingface.co (or set AHQ_SPEECH_PROXY).")
            if not get_config()["enabled"]:
                return get_state()
            full = True
            models = await _models()
        set_state(voices=_voices(models))
        timing = await check() if full or st["status"] != "ready" else {}
    except SpeechError as e:
        return await _failed(d, info, st, str(e))
    now = time.time()
    if st["status"] != "ready":
        log.info("speech ready: %s", timing)
    return set_state(status="ready", message="", error=None, failures=0, log_tail="", checked_at=now,
                     **({"ok_at": now, **timing} if timing else {}))


async def _failed(d: resources.Docker, info: dict, st: dict[str, Any], why: str) -> dict[str, Any]:
    now, started = time.time(), st["started_at"] or 0
    worked = bool(st["ok_at"]) and st["ok_at"] >= started
    try:
        from .embedder import clean_log

        tail = clean_log(await d.logs(CONTAINER, tail=40))[-4000:]
    except resources.DockerError:
        tail = ""
    state, restarts = info.get("State") or {}, int(info.get("RestartCount") or 0)
    if state.get("OOMKilled") or (state.get("Status") == "restarting" and restarts >= 2):
        limit = ((info.get("HostConfig") or {}).get("Memory") or 0) / 1024 ** 3
        why = (f"it runs out of memory (its limit is {limit:g} GB): give it more under Settings"
               if state.get("OOMKilled") else f"it keeps stopping (restarted {restarts} times): its log is below")
        return set_state(status="error", error=why, message="", checked_at=now, log_tail=tail)
    unreachable = why.startswith(("can't reach", "not ready"))
    if not worked and unreachable and now - started < STARTUP_GRACE:
        return set_state(status="starting", message="Starting: waiting for it to answer.", error=None,
                         checked_at=now, log_tail=tail)
    if not worked:
        return set_state(status="error", error=why, message="", checked_at=now, log_tail=tail)
    failures = int(st["failures"] or 0) + 1
    if failures < RESTART_AFTER:
        return set_state(status="unhealthy", failures=failures, error=why, checked_at=now, log_tail=tail,
                         message=f"Failed {failures} check(s) in a row; restarting after {RESTART_AFTER}.")
    log.warning("speech failed %d checks in a row (%s): restarting it", failures, why)
    try:
        await d.restart(CONTAINER)
    except resources.DockerError as e:
        return set_state(status="error", error=str(e), checked_at=now, log_tail=tail)
    return set_state(status="starting", failures=0, started_at=now, checked_at=now, error=why, log_tail=tail,
                     message=f"Restarted after {failures} failed checks in a row.")


async def deploy(listen_model: str, cpus: float, memory_gb: float) -> dict[str, Any]:
    """Turn it on with these settings. The work happens in ensure(), in the background."""
    save_config(enabled=True, listen_model=listen_model, cpus=cpus, memory_gb=memory_gb)
    st = set_state(status="starting", message="Deploying…", error=None, failures=0)
    _background(ensure())
    wake()
    return st


async def restart(d: resources.Docker | None = None) -> dict[str, Any]:
    await (d or resources.docker()).restart(CONTAINER)
    return set_state(status="starting", message="Restarting…", started_at=time.time(), failures=0, error=None)


async def remove(d: resources.Docker | None = None, *, remove_models: bool = False) -> dict[str, Any]:
    d = d or resources.docker()
    save_config(enabled=False)
    if d.enabled:
        await d.remove(CONTAINER)
        if remove_models:
            vol = await d.volume(VOLUME)
            if vol and (vol.get("Labels") or {}).get(LABEL) == "speech":
                await d.remove_volume(VOLUME)
    return set_state(**{**STATE_DEFAULTS, "status": "off"})


def view(docker_enabled: bool) -> dict[str, Any]:
    cfg, st = get_config(), get_state()
    return {**cfg, **{k: st[k] for k in ("status", "message", "error", "image", "speak_ms", "listen_ms",
                                         "voices", "failures", "log_tail")},
            "checked_at": _iso(st["checked_at"]), "ok_at": _iso(st["ok_at"]), "started_at": _iso(st["started_at"]),
            "speak_model": SPEAK_MODEL, "docker": docker_enabled,
            "listen_models": [{"id": k, "label": v} for k, v in LISTEN_MODELS.items()]}


async def loop() -> None:
    """Keep it deployed and working while it's enabled (runs in hq)."""
    global _wake
    _wake = asyncio.Event()
    await asyncio.sleep(5)
    while True:
        try:
            await ensure()
        except Exception as e:  # never let this loop die
            log.warning("speech check failed: %s", e)
        fast = get_config()["enabled"] and get_state()["status"] in BUSY
        try:
            await asyncio.wait_for(_wake.wait(), FAST_INTERVAL if fast else max(5.0, settings.speech_check_interval))
        except asyncio.TimeoutError:
            pass
        _wake.clear()


# --------------------------------------------------------------------------- command line


async def _cli_check(wait: float) -> int:
    if not get_config()["enabled"]:
        print("speech: not enabled")
        return 0
    deadline = time.monotonic() + wait
    while True:
        try:
            got = await check()
            print(f"speech: OK (speaks a sentence in {got['speak_ms']} ms, transcribes it in {got['listen_ms']} ms)")
            return 0
        except SpeechError as e:
            if time.monotonic() >= deadline:
                print(f"speech: FAILED: {e}")
                return 1
            await asyncio.sleep(5)


if __name__ == "__main__":
    # python -m app.speech check [seconds to keep trying, default 120]
    if len(sys.argv) < 2 or sys.argv[1] != "check":
        print("usage: python -m app.speech check [wait-seconds]")
        sys.exit(2)
    sys.exit(asyncio.run(_cli_check(float(sys.argv[2]) if len(sys.argv) > 2 else 120)))
