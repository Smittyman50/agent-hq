"""API process: REST + WebSocket + web UI, MQTT bridge, optional embedded worker.

    uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse

from .security_headers import SecurityHeaders
from .api import activity as activity_api
from .api import approvals as approvals_api
from .api import budgets as budgets_api
from .api import attachments as attachments_api
from .api import skills as skills_api
from .api import learning as learning_api
from .api import profile as profile_api
from .api import knowledge as knowledge_api
from .api import evals as evals_api
from .api import conversations as conversations_api
from .api import workitems as workitems_api
from .api import auth as auth_api
from .api import resources as resources_api
from .api import lab as lab_api
from .api import embedder as embedder_api
from .api import speech as speech_api
from .api import catalog as catalog_api
from .api import notifications as notifications_api
from .api import sentry as sentry_api
from .api import agents, avatars, desktop, memory as memory_api, providers, schedules, subagents as subagents_api, subscriptions, system, threads, tool_servers, webhooks as webhooks_api
from .broker import Broker
from .config import settings
from .db import init_db
from .runtime import Runtime, open_checkpointer
from .telemetry import setup_telemetry
from .version import VERSION

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("agent_hq")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_telemetry()
    init_db()
    from .auth import ensure_setup_code

    ensure_setup_code()  # with no account yet, log a one-time code for creating yours
    broker = Broker(settings.redis_url)
    app.state.broker = broker
    # The egress proxy reads the workbenches' rules from Valkey: make sure they're there.
    from . import db as _db, resources as _resources

    with _db.session() as s:
        await _resources.publish_egress(broker.r, s)
    async with contextlib.AsyncExitStack() as stack:
        saver = await stack.enter_async_context(open_checkpointer()) if settings.embed_worker else None
        rt = Runtime(broker, saver)
        app.state.runtime = rt
        background: list[asyncio.Task] = []
        # What you set on Settings → System, before anything below reads it.
        from . import live_settings

        live_settings.refresh()
        background.append(asyncio.create_task(live_settings.loop()))

        if settings.embed_worker:
            from .worker import Worker

            worker = Worker(rt, name=f"{settings.worker_name}-embedded", pools=settings.worker_pools,
                            concurrency=settings.worker_concurrency)
            await worker.start()
            app.state.worker = worker
            from .warm import warm

            background.append(asyncio.create_task(warm()))
            stack.push_async_callback(worker.stop)

        background.append(asyncio.create_task(memory_api.nightly_tidy_loop(broker)))
        from . import webhooks as webhooks_mod

        webhooks_mod.seal_existing()
        # Desktops and workbenches made before their tool servers had tokens get one.
        _resources.sync_tokens()
        background.append(asyncio.create_task(webhooks_api.cleanup_loop()))
        # Jobs whose queue entry was lost (a crash mid-enqueue, Valkey losing writes) go back
        # on the queue, so a schedule or goal isn't stuck behind them for ever.
        from . import reconcile

        background.append(asyncio.create_task(reconcile.loop(broker, rt)))
        # Workbenches and package servers move to a rebuilt image once they're idle.
        background.append(asyncio.create_task(_resources.auto_recreate_loop(broker.r)))
        # The local embedder (Settings -> Memory): kept deployed and checked while it's enabled.
        from . import embedder as _embedder

        background.append(asyncio.create_task(_embedder.loop()))
        # The speech service (Settings -> Voice), the same way.
        from . import speech as _speech

        background.append(asyncio.create_task(_speech.loop()))
        from . import speech_servers as _speech_servers

        background.append(asyncio.create_task(_speech_servers.loop()))
        # The sentry, when you run it from Reports -> Sentry: kept running on the current image.
        from .sentry import deploy as _sentry_deploy

        background.append(asyncio.create_task(_sentry_deploy.loop()))
        # Bearer tokens for the bundled tool servers, given to each container by Agent HQ.
        from . import tool_tokens as _tool_tokens

        background.append(asyncio.create_task(_tool_tokens.loop()))
        from . import titles

        background.append(asyncio.create_task(titles.backfill(broker)))
        from .learning import loop as learning_loop

        background.append(asyncio.create_task(learning_loop(rt)))
        from .knowledge import loop as knowledge_loop

        background.append(asyncio.create_task(knowledge_loop(broker)))
        from .evals import loop as evals_loop

        background.append(asyncio.create_task(evals_loop(rt)))
        from .budgets import loop as budgets_loop

        background.append(asyncio.create_task(budgets_loop()))  # the model price list
        from .skill_upkeep import loop as skill_upkeep_loop

        background.append(asyncio.create_task(skill_upkeep_loop(rt)))
        if settings.scheduler_enabled:
            from .scheduler import scheduler_loop

            background.append(asyncio.create_task(scheduler_loop(rt)))

        if settings.goals_enabled:
            from .workitems import runner_loop

            background.append(asyncio.create_task(runner_loop(rt)))

        from . import notifications

        notifications.ensure_defaults()  # once: the MQTT channel standing in for the old MQTT notices
        if settings.channels_enabled:
            app.state.listeners = notifications.Listeners(rt)
            background.append(asyncio.create_task(app.state.listeners.run()))

        # Follows the broker address on Settings -> System: off while it's empty.
        from .mqtt_bridge import MqttBridge

        app.state.mqtt = MqttBridge(rt)
        background.append(asyncio.create_task(app.state.mqtt.run()))
        if not settings.mqtt_url:
            log.info("no MQTT broker set (Settings -> System, or AHQ_MQTT_URL); MQTT bridge off until one is")

        try:
            yield
        finally:
            for t in background:
                t.cancel()
            await asyncio.gather(*background, return_exceptions=True)
    await broker.close()


def _fastapi_kwargs() -> dict:
    """Newer FastAPI versions trace every HTTP request by themselves. The UI polls several
    endpoints, which would bury the agent traces in Phoenix, so turn that off; agent work
    is traced per job instead."""
    import inspect

    if "telemetry" in inspect.signature(FastAPI.__init__).parameters:
        return {"telemetry": {"tracing": False, "metrics": False, "logs": False}}
    return {}


def spa_file(static_dir: Path, path: str) -> Path:
    """The file to serve for a web-app path: the file itself when it exists inside
    static_dir, else index.html (the Angular router handles the rest). Resolving first
    keeps ../ and %2e%2e segments, and symlinks, from reaching anything outside it."""
    root = static_dir.resolve()
    if path:
        f = (root / path).resolve()
        if f.is_relative_to(root) and f.is_file():
            return f
    return root / "index.html"


def create_app(lifespan_=lifespan, static_dir: Path = STATIC_DIR) -> FastAPI:
    app = FastAPI(title="Agent HQ", version=VERSION, lifespan=lifespan_, **_fastapi_kwargs())
    # Sign-in is required for /api and /ws (see app/auth.py). Added before CORS so CORS
    # wraps it and even 401s carry CORS headers for the dev server.
    app.add_middleware(auth_api.AuthMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins,
                       allow_methods=["*"], allow_headers=["*"], allow_credentials=True)
    # Outermost, so every response gets them, 401s included (app/security_headers.py).
    app.add_middleware(SecurityHeaders)
    for r in (auth_api.router, activity_api.router, budgets_api.router, approvals_api.router, attachments_api.router, skills_api.router, learning_api.router, profile_api.router, knowledge_api.router, evals_api.router, conversations_api.router, agents.router, avatars.router, desktop.router, memory_api.router, providers.router, schedules.router, subagents_api.router, tool_servers.router, catalog_api.router, resources_api.router, lab_api.router, embedder_api.router, speech_api.router, speech_api.sockets, threads.router, subscriptions.router, webhooks_api.router, webhooks_api.public, workitems_api.router,
              notifications_api.router, sentry_api.router, system.router):
        app.include_router(r)

    @app.get("/api/health")
    def health():
        return {"ok": True}

    @app.get("/api/{path:path}", include_in_schema=False)
    def api_not_found(path: str):
        raise HTTPException(404, "No such API endpoint")

    # Serve the built Angular app (copied into backend/static by the Dockerfile).
    if static_dir.is_dir():
        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            return FileResponse(spa_file(static_dir, path))

    return app


app = create_app()
