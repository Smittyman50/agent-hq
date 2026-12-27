"""Skills: written-down know-how that agents use and improve.

A skill is a short procedure with a name, *when to use it*, the steps (markdown), the tools
it relies on and, optionally, a saved workbench script that does the mechanical part.
Skills are shared by the whole team or belong to one agent, and every change is a new
version you can roll back.

How agents use them:

* Each run, the agent sees the names and one-line "when to use" of the skills that match
  the task (by meaning, when an embedding model is set in Settings → Memory; by keywords
  otherwise), and loads the full procedure with `load_skill` only when it needs it.
* Each load is recorded with the job's outcome (done / partial / failed), so a skill's
  success rate shows on the Skills page.
* Agents propose new skills or improvements with `propose_skill`. Per agent (Settings →
  Agents → Learning): **propose** (the default) sends the proposal to your Requests inbox
  to approve, edit or reject; **auto** applies it at once and tells you; **off** means
  the agent can use skills but not propose them.

Skills are instructions, so they never grant tools: approvals still apply to every call
a skill leads to.

Skills use the Agent Skills format (SKILL.md, agentskills.io) for import and export, and may
carry files (scripts/, references/, assets/) that agents read with `read_skill_file`; see
app/skills_io.py. Upkeep (usage, staleness, the scheduled review, archiving) is in
app/skill_upkeep.py.
"""

from __future__ import annotations

import asyncio
import contextvars
import difflib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlmodel import func, or_, select

from . import db, memory
from .models import AgentDef, LearningMode, Skill, SkillProposal, SkillUse, SkillVersion

log = logging.getLogger("agent_hq.skills")

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,60}$")
LIST_LIMIT = 8          # skills listed in an agent's instructions per run
LIST_ALL_UNDER = 12     # with this few skills, list them all (no matching needed)

PROPOSE_RULES = """- When you work out how to do something that will come up again (a procedure, a
  workaround, a pitfall), or a skill you used was wrong or incomplete, call
  `propose_skill` once, near the end: name it, say when to use it, write the steps
  someone else could follow, and why. To improve an existing skill, pass its name as
  `revise`. Don't propose one-off facts (those are memories) or trivial steps."""


ARCHIVED = ("archived", "retired")  # "retired" is what older rows say


def _now() -> datetime:
    return datetime.now(timezone.utc)


def status_of(k: Skill) -> str:
    return "archived" if k.status in ARCHIVED else k.status


def mode_of(agent: AgentDef) -> LearningMode:
    if agent.is_subagent:
        return LearningMode.off  # sub-agents use skills but don't write them
    try:
        return LearningMode(agent.learning_mode or "propose")
    except ValueError:
        return LearningMode.propose


# Test runs (app/evals.py) see skills "with" or "without" a proposed change without it being
# saved: {name: Skill to use instead (or add), or None to hide it}.
overlay: contextvars.ContextVar[dict[str, Skill | None] | None] = contextvars.ContextVar(
    "skill_overlay", default=None)


def visible_to(agent: AgentDef) -> list[Skill]:
    """Active skills this agent can use: team skills and its own."""
    owner = agent.parent_agent_id if agent.is_subagent else agent.id
    with db.session() as s:
        rows = list(s.exec(select(Skill).where(
            Skill.status == "active",
            or_(Skill.scope == "team", Skill.agent_id == owner)).order_by(Skill.name)).all())
    over = overlay.get()
    if over:
        rows = [k for k in rows if k.name not in over]
        rows += [k for k in over.values() if k is not None and (k.scope == "team" or k.agent_id == owner)]
        rows.sort(key=lambda k: k.name)
    return rows


def find(name: str, agent: AgentDef | None = None) -> Skill | None:
    key = (name or "").strip().lower()
    pool = visible_to(agent) if agent else None
    if pool is not None:
        return next((k for k in pool if k.name == key), None)
    with db.session() as s:
        return s.exec(select(Skill).where(Skill.name == key)).first()


# --------------------------------------------------------------------------- matching

_vec_cache: dict[tuple[str, int, str], list[float]] = {}  # (skill id, version, embedding model)


def _about(k: Skill) -> str:
    return f"{k.title}. {k.when_to_use}"


async def _learn(pool: list[Skill], model: str) -> None:
    """Embed the skills this process hasn't embedded yet."""
    missing = [k for k in pool if (k.id, k.version, model) not in _vec_cache]
    if missing:
        got = await memory.embed_texts([_about(k) for k in missing], is_query=False)
        for k, v in zip(missing, (got[0] if got and got[1] == model else [])):
            _vec_cache[(k.id, k.version, model)] = v


async def warm(tries: int = 5, wait: float = 30) -> None:
    """When a worker starts: embed what every question is compared with, which it keeps in memory.
    Otherwise the first question after a deploy waits for it: most of a second on a CPU embedder
    (seen 2026-12-27, in voice mode). Tries again while the embedder is still starting."""
    for n in range(tries):
        try:
            got = await memory.embed_texts(["warm up"], is_query=True)
            if got is None:  # no embedding model
                return
            await memory.noise_floor(got[0][0], got[1])
            with db.session() as s:
                pool = list(s.exec(select(Skill).where(Skill.status == "active")).all())
            await _learn(pool, got[1])
            return
        except Exception as e:  # the first question does it then
            log.info("couldn't prepare matching yet: %s", e)
            await asyncio.sleep(wait * (n + 1))


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]{3,}", text.lower())}


@dataclass
class _Match:
    skill: Skill
    sim: float
    margin: float | None
    strong: bool


async def relevant(agent: AgentDef, task: str, limit: int = LIST_LIMIT) -> list[Skill]:
    """The skills worth listing for this task: only those that clearly fit it, by the same
    rules as memory recall (memory.relevant), so a task no skill is about lists none. The
    agent can still find any skill with list_skills."""
    pool = visible_to(agent)
    if not pool:
        return []

    text = _about
    try:
        q = await memory.embed_texts([task], is_query=True) if task.strip() else None
        if q and q[0]:
            qvec, model = q[0][0], q[1]
            await _learn(pool, model)
            floor = await memory.noise_floor(qvec, model)
            need = float(memory.get_settings()["min_margin"])
            q_tokens = memory.tokens(task)
            found = []
            for k in pool:
                v = _vec_cache.get((k.id, k.version, model))
                strong = memory.strong_match(q_tokens, memory.tokens(f"{text(k)} {k.name.replace('_', ' ')}"))
                sim = memory.cosine(qvec, v) if v else None
                margin = sim - floor if sim is not None and floor is not None else None
                if memory.relevant(margin, strong, need):
                    found.append(_Match(k, sim or 0.0, margin, strong))
            found.sort(key=lambda m: -m.sim)
            return [m.skill for m in memory.keep_close(found)[:limit]]
    except Exception as e:  # matching must never stop the agent
        log.warning("skill matching by meaning failed, using keywords: %s", e)
    # No embedding model: with only a few skills, list them all (what fits can't be judged,
    # and a short list costs little); with more, those sharing a telling word with the task.
    if len(pool) <= min(limit, LIST_ALL_UNDER):
        return pool
    words = _words(task) - memory.GENERIC - memory.STOP
    scored = sorted(((len(words & _words(text(k) + " " + k.name.replace("_", " "))), k) for k in pool),
                    key=lambda x: -x[0])
    return [k for score, k in scored[:limit] if score > 0]


def listing(skills: list[Skill]) -> str:
    if not skills:
        return ""
    lines = [f"- {k.name}: {k.title} (use when: {k.when_to_use.strip()[:200]})" for k in skills]
    return "Skills that may fit:\n" + "\n".join(lines)


# --------------------------------------------------------------------------- use and outcomes


def record_use(skill: Skill, agent_id: str, job_id: str | None, thread_id: str | None) -> None:
    with db.session() as s:
        s.add(SkillUse(skill_id=skill.id, version=skill.version, agent_id=agent_id,
                       job_id=job_id, thread_id=thread_id))
        s.commit()


def finish_job(job_id: str | None, outcome: str) -> None:
    """Record how a job that used skills turned out."""
    if not job_id:
        return
    # "stopped": you pressed Stop, which says nothing about the skill either way.
    outcome = outcome if outcome in ("done", "partial", "failed", "stopped") else "failed"
    try:
        with db.session() as s:
            for u in s.exec(select(SkillUse).where(SkillUse.job_id == job_id,
                                                   SkillUse.outcome == "pending")).all():
                u.outcome = outcome
                s.add(u)
            s.commit()
    except Exception as e:
        log.warning("could not record skill outcomes: %s", e)


def stats(skill_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """{skill id: {uses, done, partial, failed, up, down, last_used_at}}"""
    with db.session() as s:
        q = select(SkillUse)
        if skill_ids is not None:
            q = q.where(SkillUse.skill_id.in_(skill_ids))
        rows = s.exec(q).all()
    out: dict[str, dict[str, Any]] = {}
    for u in rows:
        g = out.setdefault(u.skill_id, {"uses": 0, "done": 0, "partial": 0, "failed": 0,
                                        "pending": 0, "up": 0, "down": 0, "last_used_at": None})
        g["uses"] += 1
        g[u.outcome] = g.get(u.outcome, 0) + 1
        if u.rating in ("up", "down"):
            g[u.rating] += 1
        if g["last_used_at"] is None or u.at > g["last_used_at"]:
            g["last_used_at"] = u.at
    return out


# --------------------------------------------------------------------------- changes


def check_fields(name: str, title: str, when_to_use: str, body: str) -> str | None:
    if not NAME_RE.match(name or ""):
        return "name must be lowercase letters, digits and underscores, e.g. check_pve_backups"
    if not title.strip() or len(title) > 120:
        return "give it a short title (up to 120 characters)"
    if len(when_to_use.strip()) < 10:
        return "say when to use it (a sentence)"
    if len(body.strip()) < 20:
        return "write the steps (the procedure itself)"
    if len(body) > 20000:
        return "keep the procedure under 20,000 characters"
    return None


def create(*, name: str, title: str, when_to_use: str, body: str, tools: list[str] | None = None,
           script: str | None = None, scope: str = "team", agent_id: str | None = None,
           created_by: str = "", note: str = "", files: list[dict] | None = None,
           frontmatter: dict | None = None, origin: str = "") -> Skill:
    k = Skill(name=name, title=title.strip(), when_to_use=when_to_use.strip(), body=body.strip(),
              tools=list(tools or []), script=(script or None), scope=scope,
              agent_id=agent_id if scope == "agent" else None, created_by=created_by,
              files=list(files or []), frontmatter=dict(frontmatter or {}), origin=origin)
    with db.session() as s:
        s.add(k)
        s.add(SkillVersion(skill_id=k.id, version=1, title=k.title, when_to_use=k.when_to_use,
                           body=k.body, tools=k.tools, script=k.script, files=k.files,
                           frontmatter=k.frontmatter, created_by=created_by, note=note or "created"))
        s.commit()
        s.refresh(k)
    return k


def revise(skill_id: str, *, title: str, when_to_use: str, body: str, tools: list[str] | None,
           script: str | None, created_by: str, note: str = "", files: list[dict] | None = None,
           frontmatter: dict | None = None) -> Skill:
    """A new version. Files and frontmatter left as None stay as they are."""
    with db.session() as s:
        k = s.get(Skill, skill_id)
        k.version += 1
        k.title, k.when_to_use, k.body = title.strip(), when_to_use.strip(), body.strip()
        k.tools, k.script, k.updated_at = list(tools or []), (script or None), _now()
        if files is not None:
            k.files = list(files)
        if frontmatter is not None:
            k.frontmatter = dict(frontmatter)
        s.add(k)
        s.add(SkillVersion(skill_id=k.id, version=k.version, title=k.title,
                           when_to_use=k.when_to_use, body=k.body, tools=k.tools,
                           script=k.script, files=list(k.files or []),
                           frontmatter=dict(k.frontmatter or {}), created_by=created_by, note=note))
        s.commit()
        s.refresh(k)
    return k


def rollback(skill_id: str, version: int, by: str) -> Skill:
    with db.session() as s:
        v = s.exec(select(SkillVersion).where(SkillVersion.skill_id == skill_id,
                                              SkillVersion.version == version)).first()
    if v is None:
        raise LookupError("no such version")
    return revise(skill_id, title=v.title, when_to_use=v.when_to_use, body=v.body, tools=v.tools,
                  script=v.script, created_by=by, note=f"rolled back to version {version}",
                  files=list(v.files or []), frontmatter=dict(v.frontmatter or {}))


def archive(skill_id: str, *, reason: str = "", by: str = "") -> Skill:
    """Agents stop seeing it; its history and usage are kept, and `restore` brings it back."""
    with db.session() as s:
        k = s.get(Skill, skill_id)
        if k is None:
            raise LookupError("no such skill")
        k.status, k.archived_at = "archived", _now()
        k.archived_reason = (reason or (f"archived by {by}" if by else "")).strip()[:1000]
        s.add(k)
        s.commit()
        s.refresh(k)
    return k


def restore(skill_id: str) -> Skill:
    with db.session() as s:
        k = s.get(Skill, skill_id)
        if k is None:
            raise LookupError("no such skill")
        k.status, k.archived_at, k.archived_reason = "active", None, ""
        s.add(k)
        s.commit()
        s.refresh(k)
    return k


def diff(old: str, new: str) -> str:
    return "\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), "current", "proposed",
                                         lineterm="", n=2))


def apply_proposal(p: SkillProposal, by: str) -> Skill:
    """Carry out a proposal: a new skill or a new version of one, archiving a skill, or
    merging skills into one (a new version of the kept skill; the others are archived)."""
    who = f"imported from {p.origin}" if p.source == "import" and p.origin else f"proposed by {p.agent_name}"
    note = f"{who}: {p.reason}".strip()[:500]
    if p.action == "archive":
        return archive(p.skill_id, reason=f"{p.agent_name}: {p.reason}".strip(), by=by)
    files = list(p.files or []) if p.source == "import" or p.files else None
    frontmatter = dict(p.frontmatter or {}) if p.source == "import" or p.frontmatter else None
    if p.skill_id:
        k = revise(p.skill_id, title=p.title, when_to_use=p.when_to_use, body=p.body,
                   tools=p.tools, script=p.script, created_by=by, note=note, files=files,
                   frontmatter=frontmatter)
        if p.source == "import" and k.status in ARCHIVED:
            k = restore(k.id)  # you imported it again: you want it back
    else:
        if find(p.name) is not None:
            raise ValueError(f"a skill named {p.name} already exists")
        scope = p.scope if p.scope != "agent" or p.agent_id else "team"  # no agent to give it to
        k = create(name=p.name, title=p.title, when_to_use=p.when_to_use, body=p.body, tools=p.tools,
                   script=p.script, scope=scope, agent_id=p.agent_id or None, created_by=by,
                   note=note, files=files, frontmatter=frontmatter,
                   origin=p.origin if p.source == "import" else "")
    for other in p.merge_ids or []:
        if other != k.id:
            try:
                archive(other, reason=f"merged into {k.name}", by=by)
            except LookupError:
                pass
    return k


# Where a proposal came from when an agent wrote it (not an import or the skill review).
AGENT_SOURCES = ("agent", "reflection", "document")


def standing_rejection(name: str, base: Skill | None) -> SkillProposal | None:
    """The proposal you turned down for this skill, if that's still your latest decision on it.

    For a new skill: the latest decided proposal with this name and no base version. For a revision:
    the latest decided proposal against this skill's current version, so a no on an old
    version doesn't stop improvements to a newer one. Only agents' proposals count: a no to
    the skill review archiving or merging a skill, or to an import, isn't a no to the skill.
    """
    q = select(SkillProposal).where(SkillProposal.name == name, SkillProposal.action == "save",
                                    SkillProposal.source.in_(AGENT_SOURCES),
                                    SkillProposal.status.in_(("approved", "rejected", "applied")))
    if base is None:
        # Approving a new skill sets its skill_id, so it's a new-skill proposal if it has no
        # base_version either; otherwise the approval is missed and the old no still stands
        q = q.where(or_(SkillProposal.skill_id.is_(None), SkillProposal.base_version.is_(None)))
    else:
        q = q.where(SkillProposal.skill_id == base.id, SkillProposal.base_version == base.version)
    with db.session() as s:
        last = s.exec(q.order_by(SkillProposal.decided_at.desc())).first()
    return last if last is not None and last.status == "rejected" else None


def turned_down(agent: AgentDef, limit: int = 15) -> list[SkillProposal]:
    """Your rejections that still stand, newest first, one per skill: the team's and `agent`'s own.
    Reflections and document reviews see these so they don't propose them again."""
    with db.session() as s:
        rows = list(s.exec(select(SkillProposal).where(
            SkillProposal.status == "rejected", SkillProposal.action == "save",
            SkillProposal.source.in_(AGENT_SOURCES),
            or_(SkillProposal.scope == "team", SkillProposal.agent_id == agent.id))
            .order_by(SkillProposal.decided_at.desc()).limit(100)).all())
        bases = {k.id: k for k in s.exec(select(Skill).where(
            Skill.id.in_([p.skill_id for p in rows if p.skill_id]))).all()} if rows else {}
    out, seen = [], set()
    for p in rows:
        if p.name in seen:
            continue
        seen.add(p.name)
        if p.skill_id and p.skill_id not in bases:
            continue  # the skill is gone
        no = standing_rejection(p.name, bases.get(p.skill_id) if p.skill_id else None)
        if no is not None and no.id == p.id:
            out.append(p)
            if len(out) >= limit:
                break
    return out


def pending_count() -> int:
    with db.session() as s:
        return s.exec(select(func.count()).select_from(SkillProposal)
                      .where(SkillProposal.status == "pending")).one()


def file_listing(k: Skill) -> list[dict[str, Any]]:
    """The files that come with a skill: path and size, for agents and the UI."""
    out = []
    for f in k.files or []:
        size = len(f.get("content", "")) * 3 // 4 if f.get("encoding") == "base64" else len(
            f.get("content", "").encode())
        out.append({"path": f.get("path", ""), "bytes": size, "text": f.get("encoding") != "base64"})
    return out


def read_file(k: Skill, path: str, limit: int = 40000) -> dict[str, Any]:
    want = (path or "").strip().lstrip("./")
    f = next((f for f in k.files or [] if f.get("path") == want), None)
    if f is None:
        return {"error": f"{k.name} has no file {path!r}",
                "files": [x["path"] for x in file_listing(k)]}
    if f.get("encoding") == "base64":
        return {"path": want, "note": "a binary file; it can't be shown as text"}
    text = f.get("content", "")
    out = {"path": want, "content": text[:limit]}
    if len(text) > limit:
        out["note"] = f"cut at {limit} of {len(text)} characters"
    return out
