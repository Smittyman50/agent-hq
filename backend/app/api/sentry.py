"""Reports → Sentry: the sentry's findings and settings (docs/sentry.md).

Only your signed-in browser gets here: API tokens are refused, so a script or anything that
got hold of a token can't read the findings or quiet the sentry. Changing the settings also
needs your password (or your 2FA code if you use 2FA). Agent HQ only reads the findings
and marks them acknowledged; the sentry process writes them, and it watches for changes to
its settings made any other way (rule R2).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import func, select

from .. import auth, db
from ..models import SentryFinding, SentrySetting, SentryState
from ..sentry.rules import DEFAULT_THRESHOLDS, RULES, SEVERITIES, rule_config, thresholds

router = APIRouter(prefix="/api/sentry", tags=["sentry"])


def _browser_only(request: Request) -> Any:
    if getattr(request.state, "auth_via", "") != "session":
        raise HTTPException(403, "The sentry is only for your signed-in browser, not API tokens.")
    user = getattr(request.state, "user", None)
    if user is None:
        raise HTTPException(401, "Sign in required")
    return auth.get_user(user.id) or user


def _settings_out(row: SentrySetting) -> dict[str, Any]:
    with db.session() as s:
        hb = s.get(SentryState, "heartbeat")
    return {"enabled": row.enabled, "version": row.version,
            "updated_at": row.updated_at, "updated_by": row.updated_by,
            "rules": [{"id": rid, "title": r["title"], "about": r["about"], "default_severity": r["severity"],
                       **rule_config(row.rules, rid), "locked": rid == "R2"} for rid, r in RULES.items()],
            "thresholds": thresholds(row.thresholds), "default_thresholds": DEFAULT_THRESHOLDS,
            "severities": list(SEVERITIES), "heartbeat": (hb.value if hb else None),
            "heartbeat_at": (hb.updated_at if hb else None)}


@router.get("/settings")
def get_settings(request: Request) -> dict[str, Any]:
    _browser_only(request)
    with db.session() as s:
        row = s.get(SentrySetting, 1) or SentrySetting(id=1)
    return _settings_out(row)


class RuleIn(BaseModel):
    enabled: bool = True
    severity: str | None = None


class SettingsIn(BaseModel):
    enabled: bool
    rules: dict[str, RuleIn] = {}
    thresholds: dict[str, float] = {}
    password: str | None = None
    code: str | None = None   # your 2FA code, if you use 2FA


def _ctx(request: Request) -> dict[str, str]:
    h = {k.lower(): v for k, v in request.headers.items()}
    return {"ip": auth.client_ip(h, request.client.host if request.client else None),
            "user_agent": h.get("user-agent", "")[:300]}


def _confirmed(request: Request, password: str | None, code: str | None) -> Any:
    """You, from your browser, with your password (or 2FA code if you use 2FA)."""
    me = _browser_only(request)
    ok = (auth.check_totp(me.totp_secret, (code or "").strip()) if me.totp_secret
          else bool(password) and auth.check_password(me, password or ""))
    if not ok:
        auth.record("sentry_settings_refused", username=me.username, detail="wrong password or code",
                    **_ctx(request))
        raise HTTPException(403, "Your 2FA code isn't right." if me.totp_secret else "Your password isn't right.")
    return me


@router.put("/settings")
def put_settings(body: SettingsIn, request: Request) -> dict[str, Any]:
    me = _confirmed(request, body.password, body.code)
    ctx = _ctx(request)
    rules: dict[str, Any] = {}
    for rid, r in body.rules.items():
        if rid not in RULES:
            raise HTTPException(422, f"No rule {rid}")
        if r.severity is not None and r.severity not in SEVERITIES:
            raise HTTPException(422, f"Severity must be one of {', '.join(SEVERITIES)}")
        if rid == "R2":  # tampering is always watched, always critical
            continue
        rules[rid] = {"enabled": r.enabled, **({"severity": r.severity} if r.severity else {})}
    th = {k: float(v) for k, v in body.thresholds.items() if k in DEFAULT_THRESHOLDS and v is not None and v >= 0}
    with db.session() as s:
        row = s.get(SentrySetting, 1) or SentrySetting(id=1)
        row.enabled, row.rules, row.thresholds = body.enabled, rules, th
        row.version = (row.version or 0) + 1
        row.updated_at, row.updated_by = datetime.now(timezone.utc), me.username
        s.add(row)
        s.commit()
        s.refresh(row)
    auth.record("sentry_settings_changed", username=me.username,
                detail=f"version {row.version}, {'on' if row.enabled else 'off'}", **ctx)
    return _settings_out(row)


@router.get("/findings")
def findings(request: Request, status: str = "", severity: str = "", rule: str = "",
             limit: int = 100, before: int | None = None) -> dict[str, Any]:
    _browser_only(request)
    q = select(SentryFinding)
    if status:
        q = q.where(SentryFinding.status.in_(status.split(",")))
    if severity:
        q = q.where(SentryFinding.severity.in_(severity.split(",")))
    if rule:
        q = q.where(SentryFinding.rule.in_(rule.split(",")))
    if before:
        q = q.where(SentryFinding.id < before)
    with db.session() as s:
        rows = s.exec(q.order_by(SentryFinding.id.desc()).limit(max(1, min(limit, 500)))).all()
        open_by = dict(s.exec(select(SentryFinding.severity, func.count())
                              .where(SentryFinding.status == "open").group_by(SentryFinding.severity)).all())
    return {"findings": [_finding_out(f) for f in rows], "open": open_by}


def _finding_out(f: SentryFinding) -> dict[str, Any]:
    d = f.model_dump()
    d.pop("sig", None)
    d["rule_title"] = RULES.get(f.rule, {}).get("title", f.rule)
    return d


class StatusIn(BaseModel):
    status: str
    note: str = ""


@router.post("/findings/{finding_id}/status")
def set_status(finding_id: int, body: StatusIn, request: Request) -> dict[str, Any]:
    me = _browser_only(request)
    if body.status not in ("open", "acknowledged", "false_positive"):
        raise HTTPException(422, "status must be open, acknowledged or false_positive")
    with db.session() as s:
        f = s.get(SentryFinding, finding_id)
        if f is None:
            raise HTTPException(404, "No such finding")
        f.status, f.note = body.status, body.note.strip()[:500]
        if body.status == "open":
            f.acknowledged_at, f.acknowledged_by = None, ""
        else:
            f.acknowledged_at, f.acknowledged_by = datetime.now(timezone.utc), me.username
        s.add(f)
        s.commit()
        s.refresh(f)
        return _finding_out(f)


@router.get("/summary")
def summary(request: Request) -> dict[str, Any]:
    """Open findings by severity, for the Reports tab's badge."""
    if getattr(request.state, "auth_via", "") != "session":
        return {"open": {}}
    with db.session() as s:
        return {"open": dict(s.exec(select(SentryFinding.severity, func.count())
                                    .where(SentryFinding.status == "open")
                                    .group_by(SentryFinding.severity)).all())}


# --------------------------------------------------------------------------- running it


class ServiceIn(BaseModel):
    telegram_token: str = ""      # blank: keep the saved one
    telegram_chat: str
    port: int = 9810
    bind: str = "0.0.0.0"
    link: str = ""
    db_host: str = ""
    db_password: str = ""         # only if you created the role by hand (roles.sql)
    password: str | None = None
    code: str | None = None


class ConfirmIn(BaseModel):
    password: str | None = None
    code: str | None = None


class ChatsIn(BaseModel):
    telegram_token: str = ""


@router.get("/service")
def get_service(request: Request) -> dict[str, Any]:
    _browser_only(request)
    from .. import resources
    from ..sentry import deploy

    return deploy.view(resources.docker().enabled)


@router.put("/service", status_code=202)
async def put_service(body: ServiceIn, request: Request) -> dict[str, Any]:
    """Run the sentry with these settings, or apply new ones (its container is recreated)."""
    me = _confirmed(request, body.password, body.code)
    from .. import resources
    from ..sentry import deploy

    if not resources.docker().enabled:
        raise HTTPException(409, "Agent HQ has no Docker access, so it can't run the sentry: start the "
                                 "docker-proxy service and set AHQ_DOCKER_URL (docs/desktops-and-workbenches.md)")
    try:
        out = await deploy.deploy(telegram_token=body.telegram_token, telegram_chat=body.telegram_chat,
                                  port=body.port, bind=body.bind, link=body.link, db_host=body.db_host,
                                  db_password=body.db_password)
    except deploy.SetupError as e:
        raise HTTPException(422, str(e)) from e
    auth.record("sentry_started", username=me.username, detail=f"port {body.port}", **_ctx(request))
    return out


@router.post("/service/restart")
async def restart_service(body: ConfirmIn, request: Request) -> dict[str, Any]:
    _confirmed(request, body.password, body.code)
    from .. import resources
    from ..sentry import deploy

    if not deploy.get_config()["enabled"]:
        raise HTTPException(409, "the sentry isn't running")
    try:
        out = await deploy.restart()
    except resources.DockerError as e:
        raise HTTPException(502, str(e)) from e
    deploy.wake()
    return out


@router.post("/service/stop")
async def stop_service(body: ConfirmIn, request: Request) -> dict[str, Any]:
    """Stop running it (its container is removed; findings and settings stay)."""
    me = _confirmed(request, body.password, body.code)
    from .. import resources
    from ..sentry import deploy

    try:
        out = await deploy.remove()
    except resources.DockerError as e:
        raise HTTPException(502, str(e)) from e
    auth.record("sentry_stopped", username=me.username, **_ctx(request))
    return out


@router.post("/service/chats")
async def find_chats(body: ChatsIn, request: Request) -> dict[str, Any]:
    """The chats that have messaged the sentry's bot, to pick yours."""
    _browser_only(request)
    from ..sentry import deploy

    try:
        return {"chats": await deploy.find_chats(body.telegram_token)}
    except deploy.SetupError as e:
        raise HTTPException(422, str(e)) from e
