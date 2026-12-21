"""Health, live workers and queue depth."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from sqlmodel import select

from .. import db, live_settings
from ..models import AgentDef
from ..version import VERSION

router = APIRouter(prefix="/api/system", tags=["system"])


@router.get("/workers")
async def workers(request: Request):
    return await request.app.state.broker.workers()


@router.get("/queues")
async def queues(request: Request):
    """Pending (claimed but unacknowledged) and waiting entries per pool in use."""
    broker = request.app.state.broker
    with db.session() as s:
        pools = sorted({a.pool for a in s.exec(select(AgentDef)).all()} | {"default"})
    out = []
    for p in pools:
        length = await broker.r.xlen(broker.stream(p))
        out.append({"pool": p, "entries": length, "in_progress": await broker.pending_count(p)})
    return out


@router.get("/settings")
def system_settings():
    """What Settings → System and Security can change, by tab, with what's in effect."""
    return live_settings.describe()


@router.put("/settings")
def save_system_settings(body: dict[str, Any]):
    """Change some of them: {key: value}, or null to go back to the starting value."""
    try:
        live_settings.save(body)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    return live_settings.describe()


@router.get("/status")
async def status(request: Request):
    app = request.app
    bridge = getattr(app.state, "mqtt", None)
    ok = True
    try:
        await app.state.broker.r.ping()
    except Exception:
        ok = False
    return {"version": VERSION,
            "valkey": ok,
            "mqtt": None if bridge is None or not bridge.enabled else bridge.connected.is_set(),
            "embedded_worker": getattr(app.state, "worker", None) is not None,
            "embedder": _embedder_status()}


def _embedder_status() -> str | None:
    """The local embedder's status (ready, starting, unhealthy...), or None when it's off."""
    from .. import embedder

    return embedder.get_state()["status"] if embedder.get_config()["enabled"] else None
