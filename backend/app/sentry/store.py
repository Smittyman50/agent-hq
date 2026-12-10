"""The sentry's database access: what it reads (with its read-only role) and the findings it
writes. Agent HQ's own tables are only ever read here."""

from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func
from sqlmodel import Session, create_engine, select

from ..models import (AgentDef, ConfigChange, Job, KnowledgeCollection, KnowledgeDoc, KnowledgeSource,
                      Memory, SentryFinding, SentrySetting, SentryState, SubagentRequest, ToolCallLog,
                      UsageRecord)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class Store:
    def __init__(self, url: str, key: str = "") -> None:
        self.url = url
        self.engine = None
        if url:
            kw: dict[str, Any] = {"pool_pre_ping": True, "pool_size": 3, "max_overflow": 2}
            if url.startswith("sqlite"):
                kw = {"connect_args": {"check_same_thread": False}}
            self.engine = create_engine(url, **kw)
        self.key = key.encode() if key else b""

    def session(self) -> Session:
        if self.engine is None:
            raise RuntimeError("not set up: AHQ_SENTRY_DB_URL isn't set (start the sentry from Reports -> Sentry; docs/sentry.md)")
        return Session(self.engine, expire_on_commit=False)

    def ping(self) -> None:
        with self.session() as s:
            s.exec(select(func.count()).select_from(SentrySetting)).one()

    # ----------------------------------------------------------------- reading Agent HQ

    def settings(self) -> SentrySetting:
        with self.session() as s:
            return s.get(SentrySetting, 1) or SentrySetting(id=1, version=0)

    def max_ids(self) -> dict[str, int]:
        with self.session() as s:
            return {"tool": s.exec(select(func.max(ToolCallLog.id))).one() or 0,
                    "change": s.exec(select(func.max(ConfigChange.id))).one() or 0}

    def tool_calls(self, after_id: int, limit: int = 1000) -> list[ToolCallLog]:
        with self.session() as s:
            return list(s.exec(select(ToolCallLog).where(ToolCallLog.id > after_id)
                               .order_by(ToolCallLog.id).limit(limit)).all())

    def calls_since(self, since: datetime) -> list[ToolCallLog]:
        with self.session() as s:
            return list(s.exec(select(ToolCallLog).where(ToolCallLog.at >= since)
                               .order_by(ToolCallLog.id).limit(20000)).all())

    def findings_since(self, severity: str, since: datetime) -> list[SentryFinding]:
        with self.session() as s:
            return list(s.exec(select(SentryFinding).where(
                SentryFinding.severity == severity, SentryFinding.created_at > since,
                SentryFinding.status == "open").order_by(SentryFinding.id)).all())

    def refusals_since(self, since: datetime) -> list[ToolCallLog]:
        with self.session() as s:
            return list(s.exec(select(ToolCallLog).where(
                ToolCallLog.at >= since, ToolCallLog.outcome.in_(("blocked", "denied", "expired")))
                .order_by(ToolCallLog.id)).all())

    def changes(self, after_id: int, limit: int = 1000) -> list[ConfigChange]:
        with self.session() as s:
            return list(s.exec(select(ConfigChange).where(ConfigChange.id > after_id)
                               .order_by(ConfigChange.id).limit(limit)).all())

    # Only the columns the rules need: the sentry's database role is granted just these
    # (deploy/sentry/roles.sql), never a credential column.
    MEMORY_COLS = ("id", "text", "source", "scope", "thread_id", "created_by", "source_job_id", "updated_at")

    def memories(self, since: datetime, limit: int = 500) -> list[Any]:
        cols = [getattr(Memory, c) for c in self.MEMORY_COLS]
        with self.session() as s:
            return list(s.exec(select(*cols).where(
                Memory.updated_at > since, Memory.invalidated_at.is_(None), Memory.source != "user")
                .order_by(Memory.updated_at).limit(limit)).all())

    def recalled_documents(self, since: datetime, limit: int = 500) -> list[tuple[Any, Any, Any]]:
        """Documents changed since `since` that agents get without asking (their collection
        comes up by itself) and that someone else may have written: web pages, Git repos
        that aren't an Obsidian vault, and documents agents suggested."""
        D, S, C = KnowledgeDoc, KnowledgeSource, KnowledgeCollection
        with self.session() as s:
            rows = s.exec(
                select(D.id, D.path, D.title, D.text, D.hash, D.updated_at, D.collection_id,
                       S.kind, S.name, S.url, S.obsidian, C.name.label("collection"), C.own_content)
                .join(S, S.id == D.source_id).join(C, C.id == D.collection_id)
                .where(D.updated_at > since, C.enabled == True, C.auto_recall == True)  # noqa: E712
                .order_by(D.updated_at).limit(limit)).all()
            outside_cols = {cid for cid, kind, obsidian in s.exec(
                select(S.collection_id, S.kind, S.obsidian)).all()
                if kind == "url" or (kind == "git" and not obsidian)}
        out = []
        for r in rows:
            own = r.own_content if r.own_content is not None else r.collection_id not in outside_cols
            risky = r.kind in ("url", "agent") or (r.kind == "git" and not r.obsidian)
            if own and risky:
                doc = SimpleNamespace(id=r.id, path=r.path, title=r.title, text=r.text, hash=r.hash,
                                      updated_at=r.updated_at)
                out.append((doc, SimpleNamespace(kind=r.kind, name=r.name, url=r.url),
                            SimpleNamespace(name=r.collection)))
        return out

    # ----------------------------------------------------------------- phase 2 reads

    def new_subagents(self, since: datetime) -> list[Any]:
        A = AgentDef
        with self.session() as s:
            return list(s.exec(select(A.id, A.name, A.parent_agent_id, A.spawned_by_job_id, A.created_at)
                               .where(A.is_subagent == True, A.created_at > since)  # noqa: E712
                               .order_by(A.created_at)).all())

    def subagent_context(self, parent_ids: set[str]) -> tuple[dict[str, Any], dict[str, list[Any]], dict[str, list[Any]]]:
        """For R7: the parents' settings, their sub-agents of the last two days, and their
        approved sub-agent requests."""
        A, Q = AgentDef, SubagentRequest
        ids = list(parent_ids)
        since = _now() - timedelta(days=2)
        with self.session() as s:
            parents = {r.id: r for r in s.exec(select(A.id, A.name, A.subagent_mode, A.subagent_limits)
                                               .where(A.id.in_(ids))).all()}
            sibs: dict[str, list[Any]] = {}
            for r in s.exec(select(A.id, A.parent_agent_id, A.created_at, A.updated_at, A.retired,
                                   A.spawned_by_job_id).where(A.parent_agent_id.in_(ids),
                                                              A.created_at > since)).all():
                sibs.setdefault(r.parent_agent_id, []).append(r)
            grants: dict[str, list[Any]] = {}
            for r in s.exec(select(Q.agent_id, Q.decided_at, Q.expires_at, Q.grant)
                            .where(Q.agent_id.in_(ids), Q.status == "approved")).all():
                grants.setdefault(r.agent_id, []).append(r)
        return parents, sibs, grants

    def jobs(self, since: datetime, limit: int = 2000) -> list[Any]:
        J = Job
        with self.session() as s:
            return list(s.exec(select(J.id, J.kind, J.origin_thread_id, J.requester_agent_id,
                                      J.assignee_agent_id, J.created_at)
                               .where(J.created_at > since).order_by(J.created_at).limit(limit)).all())

    def attempts(self, job_ids: set[str]) -> dict[str, int]:
        if not job_ids:
            return {}
        with self.session() as s:
            return {i: int(n or 0) for i, n in s.exec(select(Job.id, Job.attempts)
                                                    .where(Job.id.in_(list(job_ids)))).all()}

    def usage(self, since: datetime) -> list[Any]:
        U = UsageRecord
        with self.session() as s:
            return list(s.exec(select(U.agent_id, U.at, U.input_tokens, U.output_tokens)
                               .where(U.at > since)).all())

    def agent_names(self, ids: set[str]) -> dict[str, str]:
        ids = {i for i in ids if i}
        if not ids:
            return {}
        with self.session() as s:
            return dict(s.exec(select(AgentDef.id, AgentDef.name).where(AgentDef.id.in_(ids))).all())

    # ----------------------------------------------------------------- own state

    def get_state(self, key: str) -> dict[str, Any] | None:
        with self.session() as s:
            row = s.get(SentryState, key)
            return dict(row.value or {}) if row else None

    def set_state(self, key: str, value: dict[str, Any]) -> None:
        with self.session() as s:
            row = s.get(SentryState, key) or SentryState(key=key)
            row.value, row.updated_at = value, _now()
            s.add(row)
            s.commit()

    # ----------------------------------------------------------------- findings

    def sign(self, f: SentryFinding) -> str:
        if not self.key:
            return ""
        created = aware(f.created_at).strftime("%Y-%m-%dT%H:%M:%S")
        body = "|".join([str(f.id), created, f.rule, f.severity, f.title, f.dedupe_key, f.agent_id or "",
                         hashlib.sha256((f.detail or "").encode()).hexdigest()])
        return hmac.new(self.key, body.encode(), hashlib.sha256).hexdigest()

    def _sign_tally(self, count: int, max_id: int) -> str:
        return hmac.new(self.key, f"{count}|{max_id}".encode(), hashlib.sha256).hexdigest() if self.key else ""

    def open_finding(self, dedupe_key: str, since: datetime | None) -> SentryFinding | None:
        """The finding a new draft merges into: an open one with the same key, raised since
        `since` (None: ever, open or not)."""
        with self.session() as s:
            q = select(SentryFinding).where(SentryFinding.dedupe_key == dedupe_key)
            if since is not None:
                q = q.where(SentryFinding.status == "open", SentryFinding.last_seen_at >= since)
            return s.exec(q.order_by(SentryFinding.id.desc()).limit(1)).first()

    def add(self, f: SentryFinding) -> SentryFinding:
        with self.session() as s:
            s.add(f)
            s.commit()
            s.refresh(f)
            f.sig = self.sign(f)
            s.add(f)
            s.commit()
            s.refresh(f)
        self.update_tally()
        return f

    def seen_again(self, finding_id: int, evidence: list[dict[str, Any]]) -> SentryFinding | None:
        with self.session() as s:
            f = s.get(SentryFinding, finding_id)
            if f is None:
                return None
            f.count = (f.count or 1) + 1
            f.last_seen_at = _now()
            f.evidence = (list(f.evidence or []) + evidence)[-20:]
            s.add(f)
            s.commit()
            s.refresh(f)
            return f

    def get(self, finding_id: int) -> SentryFinding | None:
        with self.session() as s:
            return s.get(SentryFinding, finding_id)

    def mark_alerted(self, finding_id: int) -> None:
        with self.session() as s:
            f = s.get(SentryFinding, finding_id)
            if f is not None:
                f.alerted_at, f.alerts = _now(), (f.alerts or 0) + 1
                s.add(f)
                s.commit()

    def acknowledge(self, finding_id: int, by: str) -> SentryFinding | None:
        with self.session() as s:
            f = s.get(SentryFinding, finding_id)
            if f is None:
                return None
            if f.status == "open":
                f.status, f.acknowledged_at, f.acknowledged_by = "acknowledged", _now(), by
                s.add(f)
                s.commit()
                s.refresh(f)
            return f

    def due_repeats(self, every: timedelta, max_alerts: int = 24) -> list[SentryFinding]:
        cutoff = _now() - every
        with self.session() as s:
            rows = s.exec(select(SentryFinding).where(
                SentryFinding.status == "open", SentryFinding.severity == "critical",
                SentryFinding.alerts < max_alerts)).all()
        return [f for f in rows if f.alerted_at is not None and aware(f.alerted_at) <= cutoff]

    def counts(self) -> dict[str, Any]:
        with self.session() as s:
            open_by = dict(s.exec(select(SentryFinding.severity, func.count()).where(
                SentryFinding.status == "open").group_by(SentryFinding.severity)).all())
            total_by = s.exec(select(SentryFinding.rule, SentryFinding.severity, func.count())
                              .group_by(SentryFinding.rule, SentryFinding.severity)).all()
        return {"open": open_by, "total": [(r, sev, n) for r, sev, n in total_by]}

    def prune(self, days: int) -> int:
        cutoff = _now() - timedelta(days=days)
        with self.session() as s:
            old = s.exec(select(SentryFinding).where(SentryFinding.created_at < cutoff,
                                                     SentryFinding.status != "open")).all()
            for f in old:
                s.delete(f)
            s.commit()
        if old:
            self.update_tally()
        return len(old)

    # ----------------------------------------------------------------- integrity

    def update_tally(self) -> None:
        if not self.key:
            return
        with self.session() as s:
            count = s.exec(select(func.count()).select_from(SentryFinding)).one()
            max_id = s.exec(select(func.max(SentryFinding.id))).one() or 0
        self.set_state("tally", {"count": count, "max_id": max_id, "sig": self._sign_tally(count, max_id)})

    def check_integrity(self) -> list[str]:
        """What doesn't match what the sentry wrote: [] when all is well."""
        if not self.key:
            return []
        problems = []
        with self.session() as s:
            rows = s.exec(select(SentryFinding).order_by(SentryFinding.id)).all()
        for f in rows:
            if not f.sig:
                problems.append(f"finding #{f.id} has no signature (not written by the sentry)")
            elif not hmac.compare_digest(f.sig, self.sign(f)):
                problems.append(f"finding #{f.id} was changed")
        tally = self.get_state("tally")
        count, max_id = len(rows), max((f.id for f in rows), default=0)
        if tally is None:
            if rows:
                problems.append("the sentry's count of its findings is missing")
        elif not hmac.compare_digest(str(tally.get("sig", "")), self._sign_tally(int(tally.get("count", -1)),
                                                                              int(tally.get("max_id", -1)))):
            problems.append("the sentry's count of its findings was changed")
        else:
            if count < int(tally["count"]):
                problems.append(f"{int(tally['count']) - count} finding(s) were deleted")
            if max_id < int(tally["max_id"]):
                problems.append(f"the newest finding (#{tally['max_id']}) was deleted")
        return problems
