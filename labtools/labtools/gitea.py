"""Gitea: repositories, Actions runs and their logs, issues and pull requests.

The inventory's `gitea` section gives the server (`url`) and, optionally, the repositories
to watch (`repos`, as owner/name), which gitea_runs checks when no repository is named.
GITEA_TOKEN is an access token: read scopes (repository, issue) for a read instance; a write
instance also needs write on issues to comment, and on the repository to rerun a run.

Actions endpoints (/repos/{owner}/{repo}/actions/...) need a recent Gitea; an older one
answers 404, which the tool reports as such.
"""

from __future__ import annotations

import re
from typing import Any

from .common import LabError, client, env, need

_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
FAILED = {"failure", "cancelled", "canceled", "timed_out", "timedout"}


def repo_path(repo: str) -> str:
    repo = (repo or "").strip().strip("/")
    if not _REPO.match(repo):
        raise LabError(f"'{repo}' isn't a repository: use owner/name, e.g. smittyman/pi-pipeline")
    return repo


async def api(method: str, path: str, **kw: Any) -> Any:
    cfg = need("gitea")
    token = env("GITEA_TOKEN")
    if not token:
        raise LabError("GITEA_TOKEN isn't set for this lab tools instance")
    base = str(cfg["url"]).rstrip("/") + "/api/v1"
    async with client(cfg, headers={"Authorization": f"token {token}", "Accept": "application/json"}) as c:
        r = await c.request(method, base + path, **kw)
        if r.status_code == 404:
            raise LabError(f"Gitea has no {path} (wrong repository or number, no access, "
                           "or a Gitea too old for this endpoint)")
        r.raise_for_status()
        ctype = r.headers.get("content-type", "")
        return r.json() if "json" in ctype else r.text


def _when(x: dict[str, Any], *keys: str) -> str:
    for k in keys:
        if x.get(k):
            return str(x[k])
    return ""


def _run(r: dict[str, Any], repo: str) -> dict[str, Any]:
    return {"repo": repo, "id": r.get("id"), "number": r.get("run_number"),
            "title": r.get("display_title") or r.get("name") or "", "workflow": r.get("path") or "",
            "event": r.get("event"), "branch": r.get("head_branch"), "status": r.get("status"),
            "conclusion": r.get("conclusion"), "started": _when(r, "started_at", "run_started_at", "created_at"),
            "url": r.get("html_url")}


def watched() -> list[str]:
    return [repo_path(x) for x in (need("gitea").get("repos") or [])]


async def repos(query: str = "", limit: int = 20) -> list[dict[str, Any]]:
    data = await api("GET", "/repos/search", params={"q": query, "limit": min(limit, 50)})
    rows = data.get("data", []) if isinstance(data, dict) else data
    return [{"repo": x.get("full_name"), "description": (x.get("description") or "")[:120],
             "private": x.get("private"), "updated": x.get("updated_at"),
             "open_issues": x.get("open_issues_count"), "open_pulls": x.get("open_pr_counter")}
            for x in rows[:limit]]


async def runs(repo: str = "", failed_only: bool = True, limit: int = 10) -> dict[str, Any]:
    targets = [repo_path(repo)] if repo else watched()
    if not targets:
        raise LabError("name a repository, or list the ones to watch under gitea: repos: in the inventory")
    out: list[dict[str, Any]] = []
    for name in targets:
        data = await api("GET", f"/repos/{name}/actions/runs", params={"limit": 50})
        rows = data.get("workflow_runs", []) if isinstance(data, dict) else []
        for r in rows:
            run = _run(r, name)
            if failed_only and (run["conclusion"] or "").lower() not in FAILED:
                continue
            out.append(run)
    out.sort(key=lambda x: x["started"], reverse=True)
    return {"repos": targets, "failed_only": failed_only, "runs": out[:limit], "more": max(0, len(out) - limit)}


async def run(repo: str, run_id: int) -> dict[str, Any]:
    name = repo_path(repo)
    info = await api("GET", f"/repos/{name}/actions/runs/{int(run_id)}")
    jobs = await api("GET", f"/repos/{name}/actions/runs/{int(run_id)}/jobs")
    rows = jobs.get("jobs", []) if isinstance(jobs, dict) else []
    out = []
    for j in rows:
        steps = j.get("steps") or []
        failed = [s.get("name") for s in steps if (s.get("conclusion") or "").lower() in FAILED]
        out.append({"job_id": j.get("id"), "name": j.get("name"), "status": j.get("status"),
                    "conclusion": j.get("conclusion"), "started": j.get("started_at"),
                    "completed": j.get("completed_at"), "failed_steps": failed})
    return {**_run(info if isinstance(info, dict) else {}, name), "jobs": out}


async def job_log(repo: str, job_id: int, tail: int = 80) -> dict[str, Any]:
    name = repo_path(repo)
    text = await api("GET", f"/repos/{name}/actions/jobs/{int(job_id)}/logs")
    lines = str(text).splitlines()
    tail = max(10, min(int(tail), 300))
    return {"repo": name, "job_id": job_id, "lines": len(lines), "tail": lines[-tail:]}


async def issues(repo: str, state: str = "open", kind: str = "issues", limit: int = 20) -> list[dict[str, Any]]:
    name = repo_path(repo)
    if state not in ("open", "closed", "all"):
        raise LabError("state: open, closed or all")
    if kind not in ("issues", "pulls"):
        raise LabError("kind: issues or pulls")
    data = await api("GET", f"/repos/{name}/issues", params={"state": state, "type": kind, "limit": min(limit, 50)})
    return [{"number": x.get("number"), "title": x.get("title"), "state": x.get("state"),
             "author": (x.get("user") or {}).get("login"), "labels": [lb.get("name") for lb in x.get("labels") or []],
             "comments": x.get("comments"), "updated": x.get("updated_at"), "url": x.get("html_url")}
            for x in (data or [])[:limit]]


async def issue(repo: str, number: int, comments: int = 5) -> dict[str, Any]:
    name = repo_path(repo)
    x = await api("GET", f"/repos/{name}/issues/{int(number)}")
    notes = await api("GET", f"/repos/{name}/issues/{int(number)}/comments")
    out = {"repo": name, "number": x.get("number"), "title": x.get("title"), "state": x.get("state"),
           "is_pull": bool(x.get("pull_request")), "author": (x.get("user") or {}).get("login"),
           "labels": [lb.get("name") for lb in x.get("labels") or []], "body": (x.get("body") or "")[:2000],
           "url": x.get("html_url"),
           "last_comments": [{"author": (c.get("user") or {}).get("login"), "at": c.get("created_at"),
                              "body": (c.get("body") or "")[:600]} for c in (notes or [])[-max(0, comments):]]}
    if out["is_pull"]:
        pr = await api("GET", f"/repos/{name}/pulls/{int(number)}")
        out.update({"head": (pr.get("head") or {}).get("ref"), "base": (pr.get("base") or {}).get("ref"),
                    "mergeable": pr.get("mergeable"), "merged": pr.get("merged")})
    return out


async def comment(repo: str, number: int, body: str) -> dict[str, Any]:
    name = repo_path(repo)
    body = (body or "").strip()
    if not body:
        raise LabError("the comment is empty")
    x = await api("POST", f"/repos/{name}/issues/{int(number)}/comments", json={"body": body[:6000]})
    return {"repo": name, "number": number, "comment_id": x.get("id"), "url": x.get("html_url")}


async def rerun(repo: str, run_id: int) -> dict[str, Any]:
    name = repo_path(repo)
    await api("POST", f"/repos/{name}/actions/runs/{int(run_id)}/rerun")
    return {"repo": name, "run_id": run_id, "rerun": "requested"}
