"""Running the sentry from the UI (Reports → Sentry → Run the sentry), like the local embedder
and desktops: Agent HQ makes and looks after its container through the Docker API
(docker-proxy), so nothing needs starting from a command line. See docs/sentry.md.

* **Turning it on** (your password or 2FA code) creates or updates the `ahq_sentry` database
  role with a generated password (app/sentry/roles.py), makes a signing key for its findings,
  keeps both and the Telegram bot token sealed with AHQ_SECRET_KEY, and starts the container
  `ahq-sentry`: Agent HQ's own image running `python -m app.sentry`, on a network of its own
  (`ahq-sentry`, shared with nothing), with the tool servers' report volume mounted read-only
  and /healthz and /metrics published on a port you choose.
* **Looked after:** every AHQ_SENTRY_CHECK_INTERVAL seconds hq makes sure the container is
  there, running and on the current image (a deploy rebuilds the image, so the sentry moves
  to the new code by itself), and reads its heartbeat to show how it's doing.
* **Turning it off** removes the container. Its findings and settings stay.

The trade-off: Agent HQ holds the sentry's database password and bot token, because it starts
the container. What still holds: the sentry runs apart from hq and the workers, reads with a
role that can't change Agent HQ, alerts on a bot Agent HQ never uses, signs its findings,
says on Telegram whenever it starts or stops, and something outside Agent HQ watches its
heartbeat. A sentry you start yourself (python -m app.sentry with deploy/sentry/sentry.env)
keeps its secrets out of Agent HQ altogether.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import socket
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.engine import make_url

from .. import db, resources
from ..config import settings
from ..models import SentryState, SystemSetting
from . import roles

log = logging.getLogger("agent_hq.sentry.deploy")

CONFIG_KEY = "sentry_deploy"        # SystemSetting: what you asked for (watched by the sentry: R2)
STATE_KEY = "sentry_deploy_state"   # SystemSetting: how it's doing
CONTAINER = "ahq-sentry"
NETWORK = "ahq-sentry"
LABEL = "agent-hq.service"
SPEC_VERSION = 1
STARTUP_GRACE = 120                 # seconds a new container may take to report in
REPORT_DIR = "/var/log/agent-hq-sentry"
SEALED_FIELDS = ("telegram_token", "db_password", "key")

CONFIG_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "telegram_token": "",     # sealed
    "telegram_chat": "",
    "port": 9810,             # /healthz and /metrics on the Docker host
    "bind": "0.0.0.0",        # 0.0.0.0: your network can reach it; 127.0.0.1: the host only
    "link": "",               # Agent HQ's address, for links in alerts
    "db_host": "",            # the database's address as the sentry reaches it ("" = Agent HQ's)
    "db_password": "",        # sealed; generated unless you set the role up by hand
    "db_password_manual": False,
    "key": "",                # sealed signing key for findings
}
STATE_DEFAULTS: dict[str, Any] = {
    "status": "off",          # off | starting | running | unhealthy | error
    "message": "", "error": None, "image": None, "started_at": None, "log_tail": "",
    "grants": None,           # roles.grants_version() last applied to its database role
}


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


def secret(cfg: dict[str, Any], name: str) -> str:
    from ..webhooks import unseal

    return unseal(cfg.get(name) or "")


def save_config(**values: Any) -> dict[str, Any]:
    from ..webhooks import seal

    for k in SEALED_FIELDS:
        if k in values and values[k]:
            values[k] = seal(values[k])
    return _save(CONFIG_KEY, CONFIG_DEFAULTS, values)


def get_state() -> dict[str, Any]:
    return _load(STATE_KEY, STATE_DEFAULTS)


def set_state(**values: Any) -> dict[str, Any]:
    return _save(STATE_KEY, STATE_DEFAULTS, values)


def heartbeat() -> tuple[dict[str, Any] | None, datetime | None]:
    with db.session() as s:
        row = s.get(SentryState, "heartbeat")
    if row is None:
        return None, None
    at = row.updated_at if row.updated_at.tzinfo else row.updated_at.replace(tzinfo=timezone.utc)
    return dict(row.value or {}), at


# --------------------------------------------------------------------------- checks


TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")


def check_config(cfg: dict[str, Any]) -> str | None:
    """What's wrong with these settings, or None."""
    if not settings.db_url.startswith("postgresql"):
        return "the sentry needs Agent HQ on Postgres (it reads with a database role of its own)"
    if not TOKEN_RE.match(secret(cfg, "telegram_token") or ""):
        return "the Telegram bot token doesn't look right (it's like 123456789:AA...; from @BotFather)"
    if not re.fullmatch(r"-?\d{3,20}", str(cfg.get("telegram_chat") or "")):
        return "the chat ID is a number: send the bot a message, then use Find my chat"
    if not 1 <= int(cfg.get("port") or 0) <= 65535:
        return "the port must be between 1 and 65535"
    if cfg.get("bind") not in ("0.0.0.0", "127.0.0.1"):
        return "reachable from must be your network or this host only"
    if cfg.get("db_host") and not re.fullmatch(r"[A-Za-z0-9._-]{1,253}(:\d{1,5})?", cfg["db_host"]):
        return "the database address is a host name or address, with :port if it isn't 5432"
    return None


def db_url(cfg: dict[str, Any], *, for_hq: bool = False) -> str:
    """The sentry's connection URL: Agent HQ's database, signed in as ahq_sentry. `for_hq`:
    as hq reaches it (to try the login), ignoring the sentry's own database address."""
    u = make_url(settings.db_url).set(username=roles.ROLE, password=secret(cfg, "db_password"))
    if cfg.get("db_host") and not for_hq:
        host, _, port = cfg["db_host"].partition(":")
        u = u.set(host=host, port=int(port) if port else u.port)
    return u.render_as_string(hide_password=False)


# --------------------------------------------------------------------------- the container


async def image_for(d: resources.Docker) -> str:
    """AHQ_SENTRY_IMAGE, else the image this hq runs on: the sentry is Agent HQ's own code."""
    if settings.sentry_image:
        return settings.sentry_image
    info = await d.inspect(socket.gethostname())
    if not info or not info.get("Image"):
        raise resources.DockerError("can't tell which image Agent HQ runs on; set AHQ_SENTRY_IMAGE")
    return info["Image"]


def report_volume() -> str:
    return f"{settings.compose_project}_sentry-reports"


def spec_hash(image: str, cfg: dict[str, Any]) -> str:
    key = json.dumps([SPEC_VERSION, image, cfg["telegram_chat"], int(cfg["port"]), cfg["bind"],
                      cfg["link"], cfg["db_host"], cfg["db_password"], cfg["telegram_token"], cfg["key"],
                      report_volume(), settings.timezone], sort_keys=True)
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def spec(image: str, cfg: dict[str, Any]) -> dict:
    labels = {LABEL: "sentry"}
    port = f"{int(cfg['port'])}/tcp"
    return {
        "Image": image,
        "Cmd": ["python", "-m", "app.sentry"],
        "Env": [f"AHQ_SENTRY_DB_URL={db_url(cfg)}",
                f"AHQ_SENTRY_TELEGRAM_TOKEN={secret(cfg, 'telegram_token')}",
                f"AHQ_SENTRY_TELEGRAM_CHAT={cfg['telegram_chat']}",
                f"AHQ_SENTRY_KEY={secret(cfg, 'key')}",
                f"AHQ_SENTRY_LINK={cfg['link'] or settings.public_url}",
                f"AHQ_SENTRY_REPORT_DIR={REPORT_DIR}",
                f"AHQ_SENTRY_HTTP_PORT={int(cfg['port'])}",
                f"TZ={settings.timezone}"],
        "ExposedPorts": {port: {}},
        "Labels": {**labels, "agent-hq.spec": spec_hash(image, cfg)},
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped"},
            "Mounts": [{"Type": "volume", "Source": report_volume(), "Target": REPORT_DIR, "ReadOnly": True}],
            "NetworkMode": NETWORK,
            "PortBindings": {port: [{"HostIp": cfg["bind"], "HostPort": str(int(cfg["port"]))}]},
            "ReadonlyRootfs": True, "Tmpfs": {"/tmp": ""}, "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges:true"],
            "NanoCpus": 500_000_000, "Memory": 512 * 1024 ** 2, "PidsLimit": 128,
        },
        "NetworkingConfig": {"EndpointsConfig": {NETWORK: {"Aliases": ["sentry"]}}},
    }


def _running(info: dict | None) -> bool:
    return bool(info) and (info.get("State") or {}).get("Status") in ("running", "restarting")


async def _stop_then_remove(d: resources.Docker) -> None:
    """Stop the old sentry before removing it, so it says on Telegram that it's stopping.

    Removing with force alone kills it outright and its goodbye is never sent. A stop that
    fails doesn't keep it from being removed."""
    try:
        await d.stop(CONTAINER)
    except resources.DockerError as e:
        log.info("sentry: couldn't stop it before removing it: %s", e)
    await d.remove(CONTAINER)


async def _create(d: resources.Docker, image: str, cfg: dict[str, Any], *, replace: bool) -> None:
    if replace:
        await _stop_then_remove(d)
    if not await d.network(NETWORK):
        await d.create_network(NETWORK, {LABEL: "sentry"})
    await d.create(CONTAINER, spec(image, cfg))
    await d.start(CONTAINER)
    set_state(status="starting", message="Starting: waiting for it to report in.", error=None,
              image=image, started_at=_now(), log_tail="")


async def _remove_compose_sentry(d: resources.Docker) -> None:
    """A sentry service left from an older docker-compose.yml would clash on the port."""
    old = await d.compose_container("sentry")
    if old:
        name = (old.get("Names") or [old.get("Id")])[0].lstrip("/")
        log.info("removing the old compose sentry container %s: the UI runs the sentry now", name)
        await d.remove(name)


async def _regrant(cfg: dict[str, Any]) -> None:
    """A newer version may read more: give its role the current grants (once per version)."""
    want = roles.grants_version()
    if get_state().get("grants") == want or not settings.db_url.startswith("postgresql"):
        return
    if cfg.get("db_password_manual"):
        set_state(message="This version of the sentry reads more of the database: run "
                          "deploy/sentry/roles.sql again (you created its role by hand).")
        return
    try:
        await asyncio.to_thread(roles.ensure_role, db.engine(), secret(cfg, "db_password"))
        set_state(grants=want)
    except roles.RoleError as e:
        log.warning("sentry: couldn't update its database role: %s", e)
        set_state(message=f"Couldn't update its database role: {e}")


_lock = asyncio.Lock()


async def ensure(d: resources.Docker | None = None) -> dict[str, Any]:
    """One look: create, start or recreate the container as needed, then read its heartbeat."""
    if _lock.locked():
        return get_state()
    async with _lock:
        return await _ensure(d or resources.docker())


async def _ensure(d: resources.Docker) -> dict[str, Any]:
    cfg = get_config()
    if not cfg["enabled"]:
        try:
            if d.enabled:
                info = await d.inspect(CONTAINER)
                if info and ((info.get("Config") or {}).get("Labels") or info.get("Labels") or {}).get(LABEL) == "sentry":
                    await _stop_then_remove(d)
        except resources.DockerError as e:
            log.warning("sentry: couldn't remove its container: %s", e)
        return get_state()
    if not d.enabled:
        return set_state(status="error", message="", error="Agent HQ has no Docker access, so it can't run "
                         "the sentry (start docker-proxy and set AHQ_DOCKER_URL)")
    await _regrant(cfg)
    try:
        await _remove_compose_sentry(d)
        image = await image_for(d)
        info = await d.inspect(CONTAINER)
        if info is None:
            await _create(d, image, cfg, replace=False)
            return get_state()
        labels = (info.get("Config") or {}).get("Labels") or info.get("Labels") or {}
        if labels.get("agent-hq.spec") != spec_hash(image, cfg):
            log.info("recreating the sentry: its image or settings changed")
            await _create(d, image, cfg, replace=True)
            return get_state()
        if not _running(info):
            await d.start(CONTAINER)
            set_state(status="starting", message="Starting it again (it had stopped).", started_at=_now())
            return get_state()
    except resources.DockerError as e:
        log.warning("sentry: %s", e)
        return set_state(status="error", error=str(e), message="")
    return await _read_heartbeat(d)


async def _read_heartbeat(d: resources.Docker) -> dict[str, Any]:
    st = get_state()
    hb, at = heartbeat()
    started = st["started_at"] or 0
    fresh = at is not None and at.timestamp() > max(started, _now() - 120)
    if fresh:
        tg = (hb or {}).get("telegram") or {}
        note = "" if tg.get("ok") is not False else f"Alerts aren't getting through: {tg.get('last_error')}"
        return set_state(status="running", error=note or None, message="", log_tail="")
    tail = ""
    try:
        tail = (await d.logs(CONTAINER, tail=30))[-3000:]
    except resources.DockerError:
        pass
    if _now() - started < STARTUP_GRACE:
        return set_state(status="starting", message="Starting: waiting for it to report in.", log_tail=tail)
    return set_state(status="unhealthy", log_tail=tail, message="",
                     error="It's running but hasn't reported in for 2 minutes; see its log below.")


# --------------------------------------------------------------------------- what the UI does


class SetupError(RuntimeError):
    pass


async def deploy(*, telegram_token: str = "", telegram_chat: str, port: int, bind: str, link: str,
                 db_host: str = "", db_password: str = "") -> dict[str, Any]:
    """Turn it on with these settings (or apply new ones). Raises SetupError on a problem."""
    cfg = get_config()
    values: dict[str, Any] = {"telegram_chat": str(telegram_chat).strip(), "port": int(port), "bind": bind,
                              "link": link.strip().rstrip("/"), "db_host": db_host.strip()}
    if telegram_token.strip():
        values["telegram_token"] = telegram_token.strip()
    trial = {**cfg, **values}
    if "telegram_token" in values:
        from ..webhooks import seal

        trial["telegram_token"] = seal(values["telegram_token"])
    problem = check_config(trial)
    if problem:
        raise SetupError(problem)
    if not secret(cfg, "key"):
        values["key"] = secrets.token_hex(32)
    if db_password.strip():
        values["db_password"], values["db_password_manual"] = db_password.strip(), True
    elif not secret(cfg, "db_password") or cfg.get("db_password_manual"):
        values["db_password"], values["db_password_manual"] = secrets.token_urlsafe(32), False
    pw = values.get("db_password") or secret(cfg, "db_password")
    manual = values.get("db_password_manual", cfg.get("db_password_manual"))
    if not manual:
        try:
            await asyncio.to_thread(roles.ensure_role, db.engine(), pw)
        except roles.RoleError as e:
            raise SetupError(str(e)) from e
    from ..webhooks import seal

    try:
        await asyncio.to_thread(roles.check_login, db_url({**cfg, **values, "db_password": seal(pw)}, for_hq=True))
    except roles.RoleError as e:
        raise SetupError(str(e)) from e
    save_config(enabled=True, **values)
    if not manual:
        set_state(grants=roles.grants_version())
    st = get_state()
    if st["status"] in ("off", "error"):
        set_state(status="starting", message="Starting…", error=None)
    _background(ensure())
    wake()
    return view(resources.docker().enabled)


async def restart(d: resources.Docker | None = None) -> dict[str, Any]:
    d = d or resources.docker()
    await d.restart(CONTAINER)
    set_state(status="starting", message="Restarting…", started_at=_now(), error=None)
    return view(d.enabled)


async def remove(d: resources.Docker | None = None) -> dict[str, Any]:
    d = d or resources.docker()
    save_config(enabled=False)
    if d.enabled:
        await d.stop(CONTAINER)    # stopped first, so it says on Telegram that it's stopping
        await d.remove(CONTAINER)
    set_state(**{**STATE_DEFAULTS, "status": "off"})
    return view(d.enabled)


async def find_chats(token: str = "") -> list[dict[str, Any]]:
    """The chats that have messaged the bot (the token given, else the saved one)."""
    from .telegram import Telegram

    token = token.strip() or secret(get_config(), "telegram_token")
    if not token:
        raise SetupError("enter the bot's token first")
    tg = Telegram(token, "x")
    try:
        return await tg.chats()
    except Exception as e:
        raise SetupError(f"Telegram: {e}") from e
    finally:
        await tg.close()


def view(docker_enabled: bool) -> dict[str, Any]:
    cfg, st = get_config(), get_state()
    hb, at = heartbeat()
    return {"enabled": cfg["enabled"], "telegram_chat": cfg["telegram_chat"],
            "telegram_token_set": bool(cfg["telegram_token"]), "port": cfg["port"], "bind": cfg["bind"],
            "link": cfg["link"], "db_host": cfg["db_host"], "db_password_manual": cfg["db_password_manual"],
            **{k: st[k] for k in ("status", "message", "error", "log_tail")},
            "started_at": _iso(st["started_at"]), "heartbeat": hb, "heartbeat_at": at.isoformat() if at else None,
            "docker": docker_enabled, "postgres": settings.db_url.startswith("postgresql"),
            "default_link": settings.public_url}


_wake: asyncio.Event | None = None
_tasks: set[asyncio.Task] = set()


def wake() -> None:
    if _wake is not None:
        _wake.set()


def _background(coro) -> None:
    t = asyncio.get_running_loop().create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def loop() -> None:
    """Keep the sentry running while it's turned on (runs in hq)."""
    global _wake
    _wake = asyncio.Event()
    await asyncio.sleep(5)
    while True:
        try:
            await ensure()
        except Exception as e:  # never let this loop die
            log.warning("sentry check failed: %s", e)
        fast = get_config()["enabled"] and get_state()["status"] == "starting"
        try:
            await asyncio.wait_for(_wake.wait(), 5.0 if fast else max(5.0, settings.sentry_check_interval))
        except asyncio.TimeoutError:
            pass
        _wake.clear()
