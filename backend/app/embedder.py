"""The local embedder: embeddings on this server's CPU, deployed and looked after from the UI.

Settings -> Memory -> Local embedder deploys Hugging Face's text-embeddings-inference (TEI)
serving nomic-embed-text v1.5 (or another model TEI supports) as a container Agent HQ
manages through the Docker API, like desktops and workbenches (app/resources.py):

* **Deploy** pulls the image, creates the container `ahq-embedder` (on the network hq and the
  workers share, as `embedder`) with the model kept in the volume `ahq-embedder-models`, and
  registers it as the model provider "Local embedder" (OpenAI-compatible, http://embedder/v1).
  Ticking *Use it for memory and knowledge* switches memory to it once it first passes its
  check, and re-embeds memories and knowledge documents.
* **Looked after:** while it's enabled, hq checks it every AHQ_EMBEDDER_CHECK_INTERVAL
  seconds (every few seconds while it starts). A missing container is created again, a
  stopped one started, one on an old image or settings recreated, and one that fails its
  check three times in a row restarted. The check is a real embedding: three texts must come
  back as finite vectors of the same size, and the two related ones must be closer than an
  unrelated one, so a server that answers but embeds nonsense fails it too.
* **Remove** removes the container (and the downloaded model, if you ask) and turns the
  provider off, so memory falls back to keywords at once instead of waiting on timeouts.

`python -m app.embedder check` runs the same check from the command line and exits non-zero
when it fails (the deploy script runs it after each deploy when the embedder is enabled).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import sys
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from . import db, resources
from .config import settings
from .models import ModelProvider, ProviderKind, SystemSetting

log = logging.getLogger("agent_hq.embedder")

CONFIG_KEY = "embedder"           # SystemSetting: what you asked for
STATE_KEY = "embedder_state"      # SystemSetting: how it's doing
CONTAINER = "ahq-embedder"
HOST = "embedder"                 # its name on the network hq and the workers share
VOLUME = "ahq-embedder-models"
LABEL = "agent-hq.service"
PROVIDER_NAME = "Local embedder"
DEFAULT_MODEL = "nomic-ai/nomic-embed-text-v1.5"
TEI = "ghcr.io/huggingface/text-embeddings-inference"
IMAGES = {"amd64": f"{TEI}:cpu-1.9", "arm64": f"{TEI}:cpu-arm64-1.9"}

MAX_BATCH_TOKENS = 2048  # see spec()
SPEC_VERSION = 3         # bump when spec() changes, so running embedders are recreated
STARTUP_GRACE = 900      # seconds a new container may take to download and load its model
RESTART_AFTER = 3        # failed checks in a row before Agent HQ restarts a running embedder
FAST_INTERVAL = 5.0      # seconds between checks while it's pulling or starting
BUSY = ("pulling", "starting")

CONFIG_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "model": DEFAULT_MODEL,
    "cpus": 4,                  # CPU cores it may use (it's quick enough with a few)
    "memory_gb": 2,
    "use_for_memory": False,    # switch memory to it once it's ready (then cleared)
    "provider_id": None,
}
STATE_DEFAULTS: dict[str, Any] = {
    "status": "off",            # off | pulling | starting | ready | unhealthy | error
    "message": "",
    "error": None,
    "image": None,
    "started_at": None,         # when Agent HQ last created, started or restarted it
    "checked_at": None,
    "ok_at": None,
    "dims": None,
    "latency_ms": None,         # the last check's embedding (three short texts), in ms
    "check_ms": None,           # the whole last check, health call included
    "failures": 0,
    "log_tail": "",
}

# Three texts for the check: the first two are about the same thing, the third isn't.
PROBE = ["search_query: is the lab network up?",
         "search_document: The lab network is up and every switch answers.",
         "search_document: Tomatoes need full sun and regular watering."]


class CheckFailed(RuntimeError):
    pass


def _now() -> float:
    return time.time()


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


def check_config(model: str, cpus: float, memory_gb: float) -> str | None:
    """What's wrong with these settings, or None."""
    model = (model or "").strip()
    if not model or " " in model or model.count("/") != 1:
        return "the model must be a Hugging Face model ID such as nomic-ai/nomic-embed-text-v1.5"
    if not 0.5 <= float(cpus) <= 64:
        return "CPUs must be between 0.5 and 64"
    if not 1 <= float(memory_gb) <= 64:
        return "memory must be between 1 and 64 GB"
    return None


# --------------------------------------------------------------------------- the container


def base_url() -> str:
    return settings.embedder_url


async def image_for(d: resources.Docker) -> str:
    """AHQ_EMBEDDER_IMAGE, else the TEI CPU image for this host's architecture."""
    if settings.embedder_image:
        return settings.embedder_image
    try:
        arch = ((await d.version()).get("Arch") or "amd64").lower()
    except resources.DockerError:
        arch = "amd64"
    return IMAGES["arm64" if arch in ("arm64", "aarch64") else "amd64"]


def spec_hash(image: str, cfg: dict[str, Any]) -> str:
    """Changes when anything the container is made from changes (then it's recreated)."""
    key = json.dumps([SPEC_VERSION, image, cfg["model"], float(cfg["cpus"]), float(cfg["memory_gb"]),
                      settings.resource_network, settings.embedder_proxy], sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def threads(cfg: dict[str, Any]) -> int:
    """Whole CPUs it may use (at least one): its thread count."""
    return max(1, int(float(cfg["cpus"])))


def spec(image: str, cfg: dict[str, Any]) -> dict:
    net = settings.resource_network
    labels = {LABEL: "embedder"}
    return {
        "Image": image,
        "Env": [f"MODEL_ID={cfg['model']}",
                "AUTO_TRUNCATE=true",            # cut long knowledge sections, don't refuse them
                "MAX_CLIENT_BATCH_SIZE=32",      # Agent HQ embeds 32 texts per request
                # TEI warms up with its longest input, 8192 tokens for nomic. At that length the
                # attention alone needs several GB, and the container is killed mid warm-up. With
                # auto-truncate, this also caps an input at 2048 tokens (~8,000 characters), more
                # than any memory or knowledge section, and warm-up fits in well under 1 GB.
                f"MAX_BATCH_TOKENS={MAX_BATCH_TOKENS}",
                # Threads to match the CPU limit. OpenMP and MKL size their pools from the
                # host's cores, not the container's quota, so on a big host they run many more
                # threads than the quota pays for and Docker keeps pausing them: slow, uneven
                # embeddings. Tokenizing is cheap, so it gets at most two.
                f"OMP_NUM_THREADS={threads(cfg)}", f"MKL_NUM_THREADS={threads(cfg)}",
                f"RAYON_NUM_THREADS={threads(cfg)}", f"TOKENIZATION_WORKERS={min(2, threads(cfg))}",
                "HUGGINGFACE_HUB_CACHE=/data",   # the model is downloaded once, into the volume
                "PORT=80",
                *([f"HTTPS_PROXY={settings.embedder_proxy}", f"HTTP_PROXY={settings.embedder_proxy}",
                   f"https_proxy={settings.embedder_proxy}", f"http_proxy={settings.embedder_proxy}",
                   "NO_PROXY=localhost,127.0.0.1", "no_proxy=localhost,127.0.0.1"]
                  if settings.embedder_proxy else [])],
        "Labels": {**labels, "agent-hq.spec": spec_hash(image, cfg)},
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped"},
            "Mounts": [{"Type": "volume", "Source": VOLUME, "Target": "/data",
                        "VolumeOptions": {"Labels": labels}}],
            "NetworkMode": net,
            "NanoCpus": int(float(cfg["cpus"]) * 1e9),
            "Memory": int(float(cfg["memory_gb"]) * 1024 ** 3),
            "SecurityOpt": ["no-new-privileges:true"],
        },
        "NetworkingConfig": {"EndpointsConfig": {net: {"Aliases": [HOST]}}},
    }


def _running(info: dict | None) -> bool:
    return bool(info) and (info.get("State") or {}).get("Status") in ("running", "restarting")


async def _create(d: resources.Docker, image: str, cfg: dict[str, Any], *, replace: bool) -> None:
    if replace:
        await d.remove(CONTAINER)
    await d.create(CONTAINER, spec(image, cfg))
    await d.start(CONTAINER)
    set_state(status="starting", message="Starting: loading the model (the first start downloads it).",
              error=None, image=image, started_at=_now(), failures=0, log_tail="")


# --------------------------------------------------------------------------- its log

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
# What TEI puts before the message: 'span: target: ', then maybe 'file.rs:20: '.
_SOURCE = re.compile(r"^(?:[\w:]+: )+(?:[\w/.-]+\.rs:\d+: )?")
_LEVEL = re.compile(r"^\S+\s+(TRACE|DEBUG|INFO|WARN|ERROR)\s+")
# What text-embeddings-inference (and the HTTP library under it) says when it can't download.
_NO_NETWORK = re.compile(r"error sending request|dns error|failed to lookup address|name or service not known|"
                         r"temporary failure in name resolution|connection refused|network is unreachable|"
                         r"operation timed out|connection timed out|certificate verify failed|"
                         r"invalid peer certificate", re.I)
_NOT_FOUND = re.compile(r"404 not found|repository not found|401 unauthorized|gated repo", re.I)


def _readable(line: str) -> str:
    """TEI logs JSON lines ({"timestamp", "level", "fields": {"message"}, "target"}): make one
    read like a plain log line, 'timestamp LEVEL target: message'. Other lines are kept."""
    if not line.lstrip().startswith("{"):
        return line
    try:
        obj = json.loads(line)
    except ValueError:
        return line
    if not isinstance(obj, dict):
        return line
    fields = obj.get("fields") if isinstance(obj.get("fields"), dict) else {}
    msg = fields.get("message") or obj.get("message") or ""
    extra = {k: v for k, v in fields.items() if k != "message"}
    if extra:
        msg += " (" + ", ".join(f"{k}={v}" for k, v in extra.items()) + ")"
    return " ".join(x for x in (obj.get("timestamp", ""), obj.get("level", ""),
                                f"{obj['target']}:" if obj.get("target") else "", str(msg)) if x)


def clean_log(text: str) -> str:
    return "\n".join(_readable(x) for x in _ANSI.sub("", text or "").strip().splitlines())


def _message(line: str) -> str:
    """A log line without its timestamp, level and source: '... INFO a: b.rs:20: Ready' -> 'Ready'."""
    line = line.strip()
    if _LEVEL.match(line):
        line = _SOURCE.sub("", _LEVEL.sub("", line))
    return line.strip()


def progress(tail: str) -> str:
    """What it's doing now, from its last log line (e.g. 'Starting download')."""
    for line in reversed(tail.splitlines()):
        msg = _message(line)
        if msg:
            return msg[:200].rstrip(".")
    return ""


def why_stuck(info: dict | None, tail: str, problem: str = "") -> str | None:
    """Why waiting won't help: it keeps exiting, can't download its model, or is ready but out
    of Agent HQ's reach. None if it might still come up."""
    state = (info or {}).get("State") or {}
    lines = tail.splitlines()
    if progress(tail) == "Ready" and "can't reach" in problem:
        return (f"It's running and says it's ready, but Agent HQ can't reach it at {base_url()}. hq and the "
                f"workers must be on the Docker network it joined, {settings.resource_network} "
                "(AHQ_RESOURCE_NETWORK): check docker-compose.yml.")
    if any(_NOT_FOUND.search(x) for x in lines):
        return ("Hugging Face doesn't have that model (or it needs a sign-in). Check the model ID under "
                "Settings, e.g. nomic-ai/nomic-embed-text-v1.5.")
    if any(_NO_NETWORK.search(x) for x in lines):
        line = next(x for x in reversed(lines) if _NO_NETWORK.search(x))
        line = ": ".join(line.rsplit(": ", 2)[-2:]).strip()  # the cause, without the request details
        return (f"It can't download the model from huggingface.co ({line[:300]}). The container is on the "
                f"Docker network {settings.resource_network}: check that it can reach the internet "
                "(DNS, firewall, or set AHQ_EMBEDDER_PROXY if your network needs a proxy).")
    restarts = int((info or {}).get("RestartCount") or 0)
    status = state.get("Status")
    memory = (((info or {}).get("HostConfig") or {}).get("Memory") or 0) / 1024 ** 3
    limit = f" (its limit is {memory:g} GB)" if memory else ""
    if state.get("OOMKilled") or (restarts >= 2 and died_warming_up(tail)):
        return (f"It runs out of memory while loading the model{limit}, so Docker kills it and it starts "
                "over. Give it more memory under Settings, or pick a smaller model.")
    # Judged by what it's doing now: one that restarted but is running again (say, warming up
    # its model) may still come up. One that's down, or going round a restart loop, won't.
    if status in ("exited", "dead") or (status == "restarting" and restarts >= 2):
        last = progress(tail)
        return (f"It keeps stopping (exit code {state.get('ExitCode', '?')}, restarted {restarts} times)"
                + (f". Its last words: {last}" if last else "") + ". Its log is below.")
    return None


def died_warming_up(tail: str) -> bool:
    """The log shows it starting again (TEI logs its Args first) after 'Warming up model', with
    no 'Ready' in between: it was killed mid warm-up, which is what running out of memory looks
    like from inside (no error line, it just stops)."""
    warming = False
    for line in tail.splitlines():
        msg = _message(line)
        if msg == "Warming up model":
            warming = True
        elif msg == "Ready":
            warming = False
        elif warming and msg.startswith("Args {"):
            return True
    return False


def restart_note(info: dict | None) -> str:
    n = int((info or {}).get("RestartCount") or 0)
    return f" It has restarted {n} time{'s' if n != 1 else ''} so far; its log shows why." if n else ""


# --------------------------------------------------------------------------- the check


def client(timeout: float = 30) -> httpx.AsyncClient:
    """How Agent HQ talks to the embedder (tests swap this for a fake one)."""
    return httpx.AsyncClient(timeout=timeout)


def _cos(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


async def check(model: str | None = None) -> dict[str, Any]:
    """Embed three texts through the embedder's OpenAI-style API and make sure the answer
    makes sense. Returns {dims, latency_ms, check_ms}: the embedding alone, and the whole
    check (health call included). Raises CheckFailed with the reason."""
    model = model or get_config()["model"]
    base = base_url()
    started = time.monotonic()
    try:
        async with client() as c:
            h = await c.get(f"{base}/health")
            if h.status_code != 200:
                raise CheckFailed(f"not ready yet (health answered {h.status_code})")
            embed_started = time.monotonic()
            r = await c.post(f"{base}/v1/embeddings", json={"model": model, "input": PROBE})
            embed_ms = round((time.monotonic() - embed_started) * 1000)
    except httpx.HTTPError as e:
        raise CheckFailed(f"can't reach {base}: {e.__class__.__name__}: {e}".rstrip(": ")) from e
    if r.status_code != 200:
        raise CheckFailed(f"embedding failed ({r.status_code}): {r.text[:300]}")
    try:
        data = sorted(r.json()["data"], key=lambda x: x["index"])
        vecs = [list(map(float, x["embedding"])) for x in data]
    except (ValueError, KeyError, TypeError) as e:
        raise CheckFailed(f"the answer isn't an embeddings response: {r.text[:200]}") from e
    if len(vecs) != len(PROBE):
        raise CheckFailed(f"asked for {len(PROBE)} embeddings, got {len(vecs)}")
    dims = {len(v) for v in vecs}
    if len(dims) != 1 or 0 in dims:
        raise CheckFailed(f"the vectors have different or zero sizes: {sorted(dims)}")
    if not all(math.isfinite(x) for v in vecs for x in v) or any(not any(v) for v in vecs):
        raise CheckFailed("the vectors contain NaN, infinity or only zeros")
    related, unrelated = _cos(vecs[0], vecs[1]), _cos(vecs[0], vecs[2])
    if related <= unrelated:
        raise CheckFailed(f"the embeddings don't make sense: related texts scored {related:.2f}, "
                          f"unrelated ones {unrelated:.2f}")
    return {"dims": dims.pop(), "latency_ms": embed_ms,
            "check_ms": round((time.monotonic() - started) * 1000)}


# --------------------------------------------------------------------------- the provider


def ensure_provider(enabled: bool = True) -> str:
    """The model provider memory uses to reach the embedder: made once, kept pointing at it."""
    cfg = get_config()
    url = f"{base_url()}/v1"
    with db.session() as s:
        p = s.get(ModelProvider, cfg["provider_id"]) if cfg["provider_id"] else None
        if p is None:
            from sqlmodel import select

            p = s.exec(select(ModelProvider).where(ModelProvider.name == PROVIDER_NAME)).first()
        if p is None:
            p = ModelProvider(name=PROVIDER_NAME, kind=ProviderKind.openai_compatible)
        p.kind, p.base_url, p.api_key, p.enabled = ProviderKind.openai_compatible, url, None, enabled
        s.add(p)
        s.commit()
        pid = p.id
    if pid != cfg["provider_id"]:
        save_config(provider_id=pid)
    return pid


def memory_uses_it() -> bool:
    from . import memory

    pid = get_config()["provider_id"]
    return bool(pid) and memory.get_settings().get("embedding_provider_id") == pid


_tasks: set[asyncio.Task] = set()


def _background(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


def use_for_memory() -> bool:
    """Point memory (and so the knowledge library) at the embedder, then re-embed what was
    embedded with another model. False when it already was."""
    from . import knowledge, memory

    cfg = get_config()
    pid = ensure_provider()
    before = memory.get_settings()
    if (before["embedding_provider_id"], before["embedding_model"]) == (pid, cfg["model"]):
        return False
    memory.save_settings({"embedding_provider_id": pid, "embedding_model": cfg["model"]})
    _background(memory.reembed())
    _background(knowledge.reembed_stale())
    log.info("memory now embeds with the local embedder (%s)", cfg["model"])
    return True


# --------------------------------------------------------------------------- looking after it

_lock = asyncio.Lock()


async def ensure(d: resources.Docker | None = None) -> dict[str, Any]:
    """One look: deploy, start, recreate or restart as needed, then check it. Returns the state.
    Does nothing when another look is already under way (e.g. a long image pull)."""
    if _lock.locked():
        return get_state()
    async with _lock:
        return await _ensure(d or resources.docker())


async def _ensure(d: resources.Docker) -> dict[str, Any]:
    cfg = get_config()
    if not cfg["enabled"]:
        # Off: make sure no container is left behind (say, one a deploy was still making
        # when you removed it). The downloaded model is kept.
        try:
            if d.enabled and await d.inspect(CONTAINER):
                await d.remove(CONTAINER)
        except resources.DockerError as e:
            log.warning("embedder: couldn't remove its container: %s", e)
        return get_state()
    if not d.enabled:
        return set_state(status="error", error="Agent HQ has no Docker access, so it can't run the "
                         "embedder (start docker-proxy and set AHQ_DOCKER_URL)", message="")
    try:
        image = await image_for(d)
        if not await d.image_exists(image):
            set_state(status="pulling", message=f"Downloading {image}…", error=None, image=image)
            await d.pull(image)
            if not get_config()["enabled"]:  # removed while it downloaded
                return get_state()
        info = await d.inspect(CONTAINER)
        if info is None:
            await _create(d, image, cfg, replace=False)
            return get_state()
        labels = (info.get("Config") or {}).get("Labels") or info.get("Labels") or {}
        if labels.get("agent-hq.spec") != spec_hash(image, cfg):
            log.info("recreating the embedder: its image or settings changed")
            await _create(d, image, cfg, replace=True)
            return get_state()
        if not _running(info):
            await d.start(CONTAINER)
            set_state(status="starting", message="Starting it again (it had stopped).",
                      started_at=_now(), failures=0)
            return get_state()
    except resources.DockerError as e:
        log.warning("embedder: %s", e)
        return set_state(status="error", error=str(e), message="")
    return await _check_and_record(d, cfg)


async def _check_and_record(d: resources.Docker, cfg: dict[str, Any]) -> dict[str, Any]:
    st = get_state()
    now = _now()
    try:
        got = await check(cfg["model"])
    except CheckFailed as e:
        started = st["started_at"] or 0
        never_ok_since_start = not st["ok_at"] or st["ok_at"] < started
        tail, info = "", None
        try:
            tail = clean_log(await d.logs(CONTAINER, tail=40))
            info = await d.inspect(CONTAINER)
        except resources.DockerError:
            pass
        if never_ok_since_start:
            # Is it stuck? A container that keeps exiting, or one that can't download its
            # model, won't get better by waiting out the grace period.
            stuck = why_stuck(info, tail, str(e))
            if stuck:
                return set_state(status="error", checked_at=now, log_tail=tail[-4000:], error=stuck,
                                 message="")
            if now - started < STARTUP_GRACE:
                return set_state(status="starting", checked_at=now, error=None, log_tail=tail[-4000:],
                                 message=f"Starting: {progress(tail) or 'waiting for the container'}. "
                                         "It answers once the model is downloaded and loaded."
                                         + restart_note(info))
        failures = int(st["failures"] or 0) + 1
        if never_ok_since_start:
            return set_state(status="error", checked_at=now, failures=failures, log_tail=tail[-4000:],
                             error=f"It hasn't worked since it started {round((now - started) / 60)} min ago: {e}",
                             message="")
        if failures >= RESTART_AFTER:
            log.warning("embedder failed %d checks in a row (%s): restarting it", failures, e)
            try:
                await d.restart(CONTAINER)
            except resources.DockerError as de:
                return set_state(status="error", error=str(de), checked_at=now, log_tail=tail[-4000:])
            return set_state(status="starting", checked_at=now, failures=0, started_at=now,
                             error=str(e), log_tail=tail[-4000:],
                             message=f"Restarted after {failures} failed checks in a row.")
        return set_state(status="unhealthy", checked_at=now, failures=failures, error=str(e),
                         log_tail=tail[-4000:],
                         message=f"Failed {failures} check(s) in a row; restarting after {RESTART_AFTER}.")
    first = st["status"] != "ready"
    ensure_provider()
    if cfg["use_for_memory"]:
        use_for_memory()
        save_config(use_for_memory=False)
    if first:
        log.info("local embedder ready: %s, %d dimensions, %d ms", cfg["model"], got["dims"], got["latency_ms"])
    return set_state(status="ready", checked_at=now, ok_at=now, failures=0, error=None, log_tail="",
                     dims=got["dims"], latency_ms=got["latency_ms"], check_ms=got["check_ms"], message="")


async def deploy(model: str, cpus: float, memory_gb: float, use_for_memory: bool) -> dict[str, Any]:
    """Turn it on with these settings. The work happens in ensure(), in the background."""
    save_config(enabled=True, model=model.strip(), cpus=cpus, memory_gb=memory_gb,
                use_for_memory=use_for_memory)
    st = get_state()
    if st["status"] in ("off", "error"):
        st = set_state(status="starting", message="Deploying…", error=None, failures=0)
    _background(ensure())
    wake()
    return st


async def restart(d: resources.Docker | None = None) -> dict[str, Any]:
    d = d or resources.docker()
    await d.restart(CONTAINER)
    return set_state(status="starting", message="Restarting…", started_at=_now(), failures=0, error=None)


async def remove(d: resources.Docker | None = None, *, remove_model: bool = False) -> dict[str, Any]:
    """Off: no container, and the provider disabled so memory falls back to keywords at once."""
    d = d or resources.docker()
    save_config(enabled=False, use_for_memory=False)
    if d.enabled:
        await d.remove(CONTAINER)
        if remove_model:
            vol = await d.volume(VOLUME)
            if vol and (vol.get("Labels") or {}).get(LABEL) == "embedder":
                await d.remove_volume(VOLUME)
    if get_config()["provider_id"]:
        ensure_provider(enabled=False)
    return set_state(**{**STATE_DEFAULTS, "status": "off"})


def view(docker_enabled: bool) -> dict[str, Any]:
    cfg, st = get_config(), get_state()
    return {**{k: cfg[k] for k in ("enabled", "model", "cpus", "memory_gb", "use_for_memory", "provider_id")},
            **{k: st[k] for k in ("status", "message", "error", "image", "dims", "latency_ms", "check_ms",
                                  "failures", "log_tail")},
            "checked_at": _iso(st["checked_at"]), "ok_at": _iso(st["ok_at"]),
            "started_at": _iso(st["started_at"]),
            "docker": docker_enabled, "in_use": memory_uses_it(), "url": f"{base_url()}/v1"}


_wake: asyncio.Event | None = None


def wake() -> None:
    if _wake is not None:
        _wake.set()


async def loop() -> None:
    """Keep it deployed and working while it's enabled (runs in hq)."""
    global _wake
    _wake = asyncio.Event()
    await asyncio.sleep(5)  # let a fresh start settle first
    while True:
        try:
            await ensure()
        except Exception as e:  # never let this loop die
            log.warning("embedder check failed: %s", e)
        fast = get_config()["enabled"] and get_state()["status"] in BUSY
        try:
            await asyncio.wait_for(_wake.wait(), FAST_INTERVAL if fast else max(5.0, settings.embedder_check_interval))
        except asyncio.TimeoutError:
            pass
        _wake.clear()


# --------------------------------------------------------------------------- command line


async def _cli_check(wait: float) -> int:
    cfg = get_config()
    if not cfg["enabled"]:
        print("local embedder: not enabled")
        return 0
    deadline = time.monotonic() + wait
    while True:
        try:
            got = await check(cfg["model"])
            print(f"local embedder: OK ({cfg['model']}, {got['dims']} dimensions, "
                  f"embeds in {got['latency_ms']} ms)")
            return 0
        except CheckFailed as e:
            if time.monotonic() >= deadline:
                print(f"local embedder: FAILED: {e}")
                return 1
            await asyncio.sleep(5)


if __name__ == "__main__":
    # python -m app.embedder check [seconds to keep trying, default 120]
    if len(sys.argv) < 2 or sys.argv[1] != "check":
        print("usage: python -m app.embedder check [wait-seconds]")
        sys.exit(2)
    sys.exit(asyncio.run(_cli_check(float(sys.argv[2]) if len(sys.argv) > 2 else 120)))
