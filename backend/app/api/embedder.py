"""Settings -> Memory -> Local embedder: deploy, check, restart and remove it (app/embedder.py)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import embedder as emb
from .. import resources as rs

router = APIRouter(prefix="/api/embedder", tags=["memory"])


class DeployIn(BaseModel):
    model: str = emb.DEFAULT_MODEL
    cpus: float = 4
    memory_gb: float = 2
    use_for_memory: bool = True   # switch memory to it once it's ready, and re-embed


@router.get("")
def get_embedder() -> dict[str, Any]:
    return emb.view(rs.docker().enabled)


@router.post("", status_code=202)
async def deploy(body: DeployIn) -> dict[str, Any]:
    """Deploy it, or apply new settings (its container is recreated; the model is kept)."""
    if not rs.docker().enabled:
        raise HTTPException(409, "Agent HQ has no Docker access, so it can't run the embedder: start the "
                                 "docker-proxy service and set AHQ_DOCKER_URL (docs/desktops-and-workbenches.md)")
    problem = emb.check_config(body.model, body.cpus, body.memory_gb)
    if problem:
        raise HTTPException(422, problem)
    await emb.deploy(body.model, body.cpus, body.memory_gb, body.use_for_memory)
    return emb.view(True)


@router.post("/check")
async def check_now() -> dict[str, Any]:
    """Look at it now (and fix what can be fixed), instead of waiting for the next check."""
    if not emb.get_config()["enabled"]:
        raise HTTPException(409, "the local embedder isn't deployed")
    await emb.ensure()
    return emb.view(rs.docker().enabled)


@router.post("/restart")
async def restart() -> dict[str, Any]:
    if not emb.get_config()["enabled"]:
        raise HTTPException(409, "the local embedder isn't deployed")
    try:
        await emb.restart()
    except rs.DockerError as e:
        raise HTTPException(502, str(e)) from e
    emb.wake()
    return emb.view(True)


@router.post("/use-for-memory")
async def use_for_memory() -> dict[str, Any]:
    """Point memory and the knowledge library at it now (it must be working)."""
    if emb.get_state()["status"] != "ready":
        raise HTTPException(409, "the local embedder isn't ready yet")
    emb.use_for_memory()
    return emb.view(rs.docker().enabled)


@router.delete("")
async def remove(remove_model: bool = False) -> dict[str, Any]:
    """Remove its container (and the downloaded model, if asked). If memory used it, memory
    falls back to keyword search until you pick another embedding model."""
    try:
        await emb.remove(remove_model=remove_model)
    except rs.DockerError as e:
        raise HTTPException(502, str(e)) from e
    return emb.view(rs.docker().enabled)
