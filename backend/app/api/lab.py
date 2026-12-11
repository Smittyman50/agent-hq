"""Lab tools from the UI: instances (resources of kind "lab") and Lab setup.

See app/lab.py. An instance's description, scope, agents and container buttons use the
ordinary Resources endpoints (app/api/resources.py); these add what only lab tools have.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import Session

from .. import lab
from .. import resources as rs
from ..db import get_session
from ..models import Resource, _now
from ..webhooks import seal
from .resources import _view

router = APIRouter(prefix="/api/lab", tags=["lab"])


class InstanceIn(BaseModel):
    name: str
    integrations: list[str]
    access: str = "read"
    env: dict[str, str] = {}
    scope: str = "shared"
    description: str = ""
    agent_ids: list[str] = []


class InstanceUpdate(BaseModel):
    integrations: list[str] | None = None
    access: str | None = None
    # Credentials: send an encrypted value back as is to keep it; an empty one removes it.
    env: dict[str, str] | None = None


class SetupIn(BaseModel):
    inventory: str | None = None
    ca_pem: str | None = None
    known_hosts: str | None = None


class KeyIn(BaseModel):
    replace: bool = False


class ScanIn(BaseModel):
    targets: list[str] | None = None   # host or host:port; default: the inventory's ssh_hosts


class TrustIn(BaseModel):
    lines: list[str]


def _instance(s: Session, res_id: str) -> Resource:
    res = s.get(Resource, res_id)
    if not res or res.kind != lab.LAB:
        raise HTTPException(404, "lab tools instance not found")
    return res


async def _setup_reply(s: Session, recreated: list[str], warnings: list[str] | None = None) -> dict[str, Any]:
    return {"setup": lab.setup_view(), "recreated": recreated, "warnings": warnings or []}


@router.get("")
async def overview(s: Session = Depends(get_session)) -> dict[str, Any]:
    d = rs.docker()
    image_ready = None
    if d.enabled:
        try:
            image_ready = await d.image_exists(lab.image())
        except rs.DockerError:
            image_ready = None
    return {"integrations": lab.catalog(), "setup": lab.setup_view(), "starters": await lab.starters(s, d),
            "image": lab.image(), "image_ready": image_ready, "docker": d.enabled}


@router.post("/instances", status_code=201)
async def create_instance(body: InstanceIn, request: Request, s: Session = Depends(get_session)):
    res = await lab.create(s, name=body.name, integrations=body.integrations, access=body.access, env=body.env,
                           scope=body.scope, description=body.description, agent_ids=body.agent_ids)
    s.commit()
    s.refresh(res)
    return await _view(s, res, request)


@router.put("/instances/{res_id}")
async def update_instance(res_id: str, body: InstanceUpdate, request: Request, s: Session = Depends(get_session)):
    res = _instance(s, res_id)
    await lab.update(s, res, integrations=body.integrations, access=body.access, env=body.env)
    s.commit()
    s.refresh(res)
    return await _view(s, res, request)


@router.post("/starter")
async def starter(request: Request, s: Session = Depends(get_session)):
    """Create the starter instances whose names are free (no credentials yet)."""
    made = []
    for x in await lab.starters(s):
        if x["taken"]:
            continue
        made.append(await lab.create(s, name=x["name"], integrations=x["integrations"], access=x["access"],
                                     description=x["description"]))
    s.commit()
    if not made:
        raise HTTPException(409, "the starter instances already exist (or their names are taken)")
    return [await _view(s, r, request) for r in made]


@router.put("/setup")
async def save_setup(body: SetupIn, s: Session = Depends(get_session)):
    """Save the inventory, CA certificate and known_hosts, then recreate the instances
    Agent HQ runs so they read them."""
    values: dict[str, Any] = {}
    warnings: list[str] = []
    if body.inventory is not None:
        _, warnings = lab.check_inventory(body.inventory)
        values["inventory"] = body.inventory if body.inventory.endswith("\n") or not body.inventory else body.inventory + "\n"
    if body.ca_pem is not None:
        values["ca_pem"] = lab.check_ca(body.ca_pem)
    if body.known_hosts is not None:
        values["known_hosts"] = lab.check_known_hosts(body.known_hosts)
    before = lab.get_setup()
    if all(before.get(k, "") == v for k, v in values.items()):
        return await _setup_reply(s, [], warnings)
    lab.save_setup(s, **values)
    s.commit()
    only_ssh = set(k for k, v in values.items() if before.get(k, "") != v) == {"known_hosts"}
    recreated = await lab.recreate_all(s, only_ssh=only_ssh)
    s.commit()
    return await _setup_reply(s, recreated, warnings)


@router.post("/setup/ssh-key")
async def ssh_key(body: KeyIn, s: Session = Depends(get_session)):
    """Make the SSH key pair write instances use for the ssh integration."""
    if lab.get_setup().get("ssh_private") and not body.replace:
        raise HTTPException(409, "there is already a key; replace it only if you mean to (hosts need the new public key)")
    private, public = lab.make_ssh_key()
    lab.save_setup(s, ssh_private=seal(private), ssh_public=public)
    s.commit()
    recreated = await lab.recreate_all(s, only_ssh=True)
    s.commit()
    return await _setup_reply(s, recreated)


@router.post("/setup/scan")
async def scan(body: ScanIn):
    """Read each host's SSH key (nothing is logged in to) and say whether it's trusted yet."""
    setup = lab.get_setup()
    targets = body.targets if body.targets is not None else lab.ssh_targets(setup.get("inventory") or "")
    if not targets:
        raise HTTPException(422, "no hosts to scan: add ssh_hosts to the inventory first")
    try:
        results = await lab.scan_host_keys(targets[:50])
    except rs.DockerError as e:
        raise HTTPException(502, str(e)) from e
    return {"results": lab.mark_known(results, setup.get("known_hosts") or "")}


@router.post("/setup/trust")
async def trust(body: TrustIn, s: Session = Depends(get_session)):
    """Add the host keys you confirmed to known_hosts (replacing a host's older key of the
    same type), then recreate the write instances with the ssh integration."""
    if not body.lines:
        raise HTTPException(422, "nothing to trust")
    known = lab.trust(lab.get_setup().get("known_hosts") or "", body.lines)
    lab.save_setup(s, known_hosts=known)
    s.commit()
    recreated = await lab.recreate_all(s, only_ssh=True)
    s.commit()
    return await _setup_reply(s, recreated)


@router.post("/instances/{res_id}/token", status_code=200)
async def new_token(res_id: str, request: Request, s: Session = Depends(get_session)):
    """Give the instance a new bearer token (and its tool server the matching header)."""
    import secrets

    res = _instance(s, res_id)
    res.lab = {**(res.lab or {}), "token": seal(secrets.token_urlsafe(32))}
    lab.sync_server(s, res)
    if res.managed and res.container:
        await lab.start(res, rs.docker())
    res.updated_at = _now()
    s.add(res)
    s.commit()
    return await _view(s, res, request)
