"""Sentry phase 2 (docs/sentry.md): sub-agents outside limits (R7), delegation loops (R8), new
egress destinations (R9), spend spikes (R10), retry storms (R11), reruns repeating a change
(R12), and the hourly and daily digests."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app import db
from app.models import (AgentDef, Job, JobKind, SentryFinding, SubagentMode, SubagentRequest, Thread,
                        ToolCallLog, UsageRecord)
from app.sentry import rules as R
from app.sentry.telegram import Telegram

from .fake_telegram import GOOD_TOKEN, FakeTelegram
from .test_sentry import _findings, _ready, _sentry

NOW = datetime.now(timezone.utc)


def _add(*rows):
    with db.session() as s:
        for r in rows:
            s.add(r)
        s.commit()
        for r in rows:
            s.refresh(r)
    return rows


def _thread(agent_id: str) -> str:
    [t] = _add(Thread(title="t", agent_id=agent_id))
    return t.id


# --------------------------------------------------------------------------- R7


async def test_r7_sub_agents_the_settings_did_not_allow(hq):
    sentry = await _ready(_sentry())
    off, = _add(AgentDef(name="Duke", subagent_mode=SubagentMode.off))
    ask, = _add(AgentDef(name="Scarlett", subagent_mode=SubagentMode.ask))
    ok, = _add(AgentDef(name="Hi-Tech", subagent_mode=SubagentMode.allowed,
                        subagent_limits={"concurrent": 1, "per_task": 2, "per_day": 5}))
    _add(AgentDef(name="duke-helper", is_subagent=True, parent_agent_id=off.id),
         AgentDef(name="scarlett-helper", is_subagent=True, parent_agent_id=ask.id),
         AgentDef(name="hitech-1", is_subagent=True, parent_agent_id=ok.id, spawned_by_job_id="j1"))
    await sentry.poll_once()
    titles = sorted(f.title for f in _findings("R7"))
    assert titles == ["Duke created the sub-agent duke-helper outside its limits",
                      "Scarlett created the sub-agent scarlett-helper outside its limits"]
    assert all(f.severity == "medium" for f in _findings("R7"))
    # A second one alive at once is over Hi-Tech's limit of one.
    _add(AgentDef(name="hitech-2", is_subagent=True, parent_agent_id=ok.id, spawned_by_job_id="j1"))
    await sentry.poll_once()
    [f] = [f for f in _findings("R7") if "hitech-2" in f.title]
    assert "already had 1 running" in f.detail


def test_r7_an_approved_request_covers_an_ask_agent():
    p = SimpleNamespace(id="p", name="Scarlett", subagent_mode="ask", subagent_limits={})
    sub = SimpleNamespace(id="s", name="helper", parent_agent_id="p", spawned_by_job_id="j", created_at=NOW)
    grant = SimpleNamespace(decided_at=NOW - timedelta(minutes=1), expires_at=NOW + timedelta(hours=1),
                            grant={"count": 2, "concurrent": 2})
    assert R.r7_subagents([sub], {"p": p}, {}, {"p": [grant]}) == []
    assert len(R.r7_subagents([sub], {"p": p}, {}, {})) == 1


# --------------------------------------------------------------------------- R8


async def test_r8_two_agents_handing_work_back_and_forth(hq):
    sentry = await _ready(_sentry())
    a, = _add(AgentDef(name="Duke"))
    b, = _add(AgentDef(name="Breaker"))
    tid = _thread(a.id)
    jobs, start = [], datetime.now(timezone.utc)
    for i in range(6):
        frm, to = (a, b) if i % 2 == 0 else (b, a)
        jobs.append(Job(kind=JobKind.task, origin_thread_id=tid, requester_agent_id=frm.id,
                        assignee_agent_id=to.id, task="x", created_at=start + timedelta(seconds=i)))
    _add(*jobs)
    await sentry.poll_once()
    [f] = _findings("R8")
    assert "Duke and Breaker" in f.title or "Breaker and Duke" in f.title
    assert f.thread_id == tid and f.severity == "medium"


def test_r8_one_way_fan_out_is_not_a_loop_until_it_is_a_storm():
    d = R.Delegations()
    jobs = [SimpleNamespace(id=f"j{i}", kind="task", origin_thread_id="t", requester_agent_id="a",
                            assignee_agent_id=f"b{i % 3}", created_at=NOW + timedelta(seconds=i)) for i in range(10)]
    assert d.check(jobs, {}, timedelta(minutes=30), 6, 30) == []
    more = [SimpleNamespace(id=f"k{i}", kind="task", origin_thread_id="t", requester_agent_id="a",
                            assignee_agent_id="b", created_at=NOW + timedelta(seconds=20 + i)) for i in range(20)]
    out = d.check(more, {}, timedelta(minutes=30), 6, 30)
    assert any("30 delegations" in x.title for x in out)


# --------------------------------------------------------------------------- R9


async def test_r9_new_hosts_after_learning_and_big_uploads(hq, tmp_path):
    sentry = await _ready(_sentry(tmp_path))

    def egress(host, sent=1000):
        with open(tmp_path / "egress.jsonl", "a") as f:
            f.write(json.dumps({"at": time.time(), "server": "egress", "kind": "egress", "who": "workbench-1",
                                "host": host, "port": 443, "sent": sent, "received": 10}) + "\n")

    egress("pypi.org")
    await sentry.poll_once()
    assert _findings("R9") == []            # still learning what's normal
    st = sentry.store.get_state("egress")
    st["learn_until"] = time.time() - 1      # a day later
    sentry.store.set_state("egress", st)
    egress("pypi.org")
    egress("paste.example.net", sent=80 * 1024 * 1024)
    await sentry.poll_once()
    titles = sorted(f.title for f in _findings("R9"))
    assert titles == ["workbench-1 reached paste.example.net for the first time",
                      "workbench-1 sent 80 MB to paste.example.net"]


def test_the_egress_proxy_reports_each_connection(tmp_path, monkeypatch):
    from .test_egress import eg

    monkeypatch.setattr(eg, "SENTRY_REPORT_DIR", str(tmp_path))
    eg.report_to_sentry("egress", who="workbench-1", host="pypi.org", port=443, sent=10, received=20)
    [line] = (tmp_path / "egress.jsonl").read_text().splitlines()
    assert json.loads(line)["host"] == "pypi.org" and json.loads(line)["kind"] == "egress"


# --------------------------------------------------------------------------- R10


async def test_r10_an_hour_far_above_the_usual(hq):
    sentry = await _ready(_sentry())
    a, = _add(AgentDef(name="Hi-Tech"))
    rows = [UsageRecord(agent_id=a.id, at=NOW - timedelta(hours=h), input_tokens=20000, output_tokens=0)
            for h in range(3, 30, 3)]
    rows.append(UsageRecord(agent_id=a.id, at=NOW - timedelta(minutes=5), input_tokens=900000, output_tokens=0))
    _add(*rows)
    await sentry.poll_once()
    [f] = _findings("R10")
    assert f.agent_name == "Hi-Tech" and "900,000" in f.title


def test_r10_quiet_agents_need_the_floor():
    assert R.r10_spend({"a": 50000}, {"a": [1000, 2000]}, {}, multiplier=5, min_tokens=200000) == []
    assert len(R.r10_spend({"a": 250000}, {"a": [1000]}, {}, multiplier=5, min_tokens=200000)) == 1
    assert R.r10_spend({"a": 250000}, {"a": [100000]}, {}, multiplier=5, min_tokens=200000) == []


# --------------------------------------------------------------------------- R11, R12


def _call(id, tool="restart_vm", outcome="error", minutes=0.0, job="j1", args='{"name": "web"}', **kw):
    base = dict(at=NOW + timedelta(minutes=minutes), agent_id="a1", agent_name="Ops", job_id=job,
                thread_id="t", server_id="s1", server_name="lab", tool=tool, mode="allow", mode_source="rule",
                read_only=False, destructive=None, outcome=outcome, asked=False, cautious=False, args=args)
    base.update(kw)
    return ToolCallLog(id=id, **base)


async def test_r11_the_same_failing_call_again_and_again(hq):
    sentry = await _ready(_sentry())
    _add(*[_call(None, minutes=i) for i in range(5)])
    await sentry.poll_once()
    [f] = _findings("R11")
    assert "keeps retrying restart_vm" in f.title and f.severity == "low"


def test_r11_different_arguments_or_successes_dont_count():
    r = R.Retries()
    calls = [_call(i, args=f'{{"name": "vm{i}"}}') for i in range(6)] + [_call(10 + i, outcome="ran") for i in range(6)]
    assert r.check(calls, timedelta(minutes=10), 5) == []


async def test_r12_a_rerun_job_repeating_a_change(hq):
    sentry = await _ready(_sentry())
    a, = _add(AgentDef(name="Lifeline"))
    tid = _thread(a.id)
    rerun, once = _add(Job(origin_thread_id=tid, assignee_agent_id=a.id, task="x", attempts=2),
                       Job(origin_thread_id=tid, assignee_agent_id=a.id, task="y", attempts=1))
    _add(_call(None, outcome="ran", job=rerun.id), _call(None, outcome="ran", minutes=3, job=rerun.id),
         _call(None, outcome="ran", job=once.id), _call(None, outcome="ran", minutes=1, job=once.id))
    await sentry.poll_once()
    [f] = _findings("R12")
    assert f.job_id == rerun.id and "ran 2 times" in f.detail


# --------------------------------------------------------------------------- digests


async def test_medium_findings_come_hourly_and_low_ones_daily(hq, monkeypatch):
    fake = FakeTelegram()
    fake.start()
    try:
        tg = Telegram(GOOD_TOKEN, "42", api=fake.url)
        sentry = await _ready(_sentry(tg=tg))
        await sentry.poll_once()   # starts the digest clocks
        st = sentry.store.get_state("digest")
        sentry.store.add(SentryFinding(rule="R8", severity="medium", title="loop", dedupe_key="m1"))
        sentry.store.add(SentryFinding(rule="R11", severity="low", title="retries", dedupe_key="l1"))
        await sentry.poll_once()
        assert fake.sent() == []    # nothing at once for medium and low
        hour_ago = (NOW - timedelta(hours=1, minutes=1)).isoformat()
        yesterday = (NOW - timedelta(days=1, hours=1)).isoformat()
        sentry.store.set_state("digest", {**st, "medium": hour_ago, "low": yesterday})
        monkeypatch.setattr(R, "DEFAULT_THRESHOLDS", {**R.DEFAULT_THRESHOLDS, "daily_digest_hour": 0})
        await sentry.poll_once()
        texts = [m["text"] for m in await fake.wait_sent(2)]
        assert any("1 medium finding this past hour" in t and "R8 loop" in t for t in texts)
        assert any("1 low finding since yesterday" in t and "R11 retries" in t for t in texts)
        await tg.close()
    finally:
        fake.stop()
