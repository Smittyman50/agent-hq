"""The gitea integration: failed runs across watched repositories, a run's failing steps, a
job's log tail, issues, and its write tools."""

from __future__ import annotations

import httpx
import pytest
import respx

from labtools import gitea
from labtools.common import LabError

API = "https://git.lab/api/v1"


def _run(i, conclusion, started):
    return {"id": i, "run_number": i, "display_title": f"build {i}", "path": "build.yml", "event": "push",
            "head_branch": "main", "status": "completed", "conclusion": conclusion, "started_at": started,
            "html_url": f"https://git.lab/runs/{i}"}


@respx.mock
async def test_failed_runs_across_watched_repos_newest_first():
    respx.get(f"{API}/repos/lab/pi-pipeline/actions/runs").respond(json={"workflow_runs": [
        _run(7, "failure", "2026-12-11T10:00:00Z"), _run(6, "success", "2026-12-11T09:00:00Z")]})
    respx.get(f"{API}/repos/lab/agent-hq/actions/runs").respond(json={"workflow_runs": [
        _run(41, "cancelled", "2026-12-11T11:00:00Z")]})
    out = await gitea.runs()
    assert out["repos"] == ["lab/pi-pipeline", "lab/agent-hq"]
    assert [(r["repo"], r["id"]) for r in out["runs"]] == [("lab/agent-hq", 41), ("lab/pi-pipeline", 7)]
    assert respx.calls.last.request.headers["authorization"] == "token gt"
    everything = await gitea.runs("lab/pi-pipeline", failed_only=False)
    assert [r["id"] for r in everything["runs"]] == [7, 6]


@respx.mock
async def test_run_jobs_failing_steps_and_log_tail():
    respx.get(f"{API}/repos/lab/pi-pipeline/actions/runs/7").respond(json=_run(7, "failure", "2026-12-11T10:00:00Z"))
    respx.get(f"{API}/repos/lab/pi-pipeline/actions/runs/7/jobs").respond(json={"jobs": [
        {"id": 70, "name": "kernel", "status": "completed", "conclusion": "failure",
         "steps": [{"name": "checkout", "conclusion": "success"}, {"name": "make", "conclusion": "failure"}]}]})
    run = await gitea.run("lab/pi-pipeline", 7)
    assert run["jobs"][0]["failed_steps"] == ["make"] and run["jobs"][0]["job_id"] == 70
    respx.get(f"{API}/repos/lab/pi-pipeline/actions/jobs/70/logs").respond(
        text="\n".join(f"line {i}" for i in range(200)), headers={"content-type": "text/plain"})
    log = await gitea.job_log("lab/pi-pipeline", 70, tail=20)
    assert log["lines"] == 200 and log["tail"][-1] == "line 199" and len(log["tail"]) == 20


@respx.mock
async def test_issue_with_comments_and_pull_details():
    respx.get(f"{API}/repos/lab/agent-hq/issues/12").respond(json={
        "number": 12, "title": "Lab tools UI", "state": "open", "pull_request": {"merged": False},
        "user": {"login": "smittyman"}, "labels": [{"name": "feature"}], "body": "x"})
    respx.get(f"{API}/repos/lab/agent-hq/issues/12/comments").respond(json=[
        {"user": {"login": "a"}, "created_at": "t1", "body": "first"}, {"user": {"login": "b"}, "created_at": "t2", "body": "second"}])
    respx.get(f"{API}/repos/lab/agent-hq/pulls/12").respond(json={
        "head": {"ref": "feature"}, "base": {"ref": "main"}, "mergeable": True, "merged": False})
    out = await gitea.issue("lab/agent-hq", 12, comments=1)
    assert out["is_pull"] and out["base"] == "main" and [c["body"] for c in out["last_comments"]] == ["second"]


@respx.mock
async def test_errors_are_plain():
    respx.get(f"{API}/repos/lab/old/actions/runs").respond(404)
    with pytest.raises(LabError, match="too old"):
        await gitea.runs("lab/old")
    with pytest.raises(LabError, match="owner/name"):
        await gitea.runs("not a repo")


@respx.mock
async def test_comment_and_rerun():
    route = respx.post(f"{API}/repos/lab/pi-pipeline/issues/3/comments").respond(201, json={"id": 9, "html_url": "u"})
    assert (await gitea.comment("lab/pi-pipeline", 3, "Runner restarted"))["comment_id"] == 9
    assert b"Runner restarted" in route.calls.last.request.content
    rerun = respx.post(f"{API}/repos/lab/pi-pipeline/actions/runs/7/rerun").respond(201)
    assert (await gitea.rerun("lab/pi-pipeline", 7))["rerun"] == "requested" and rerun.called
