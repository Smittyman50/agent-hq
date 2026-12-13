"""Skills: listing and loading, proposals under each learning mode, outcomes, versions."""

from __future__ import annotations

from sqlmodel import select

from app import db, skills

from .test_memory import embed_server  # noqa: F401  (fixture)
from app.models import SkillUse

BACKUPS = {"name": "check_pve_backups", "title": "Check Proxmox backups",
           "when_to_use": "When asked whether last night's Proxmox backups worked.",
           "body": "1. Open PBS on rewind.\n2. Check the TrueNAS datastore's last job.\n3. Report failures first."}


async def test_agents_list_load_and_follow_skills_and_outcomes_are_recorded(hq):
    await hq.start_worker()
    k = (await hq.http.post("/api/skills", json=BACKUPS)).json()
    assert k["version"] == 1 and k["versions"][0]["note"] == "created" and k["created_by"] == "tester"
    a = await hq.agent(name="Duke", model="fake:skilled")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "did the backups run last night?")
    [reply] = await hq.wait_agent_replies(t["id"], 1)
    assert reply.startswith("Following check_pve_backups v1: 1. Open PBS on rewind.")
    with db.session() as s:
        [use] = s.exec(select(SkillUse)).all()
    assert use.outcome == "done" and use.version == 1
    listed = (await hq.http.get("/api/skills")).json()[0]
    assert listed["stats"]["uses"] == 1 and listed["success_rate"] == 1.0


async def test_retired_and_other_agents_skills_are_not_listed(hq):
    await hq.start_worker()
    other = await hq.agent(name="Scarlett", model="fake:worker")
    k = (await hq.http.post("/api/skills", json={**BACKUPS, "scope": "agent", "agent_id": other["id"]})).json()
    a = await hq.agent(name="Duke", model="fake:skilled")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "backups?")
    assert (await hq.wait_agent_replies(t["id"], 1))[0].startswith("skill tools: ")
    await hq.http.put(f"/api/skills/{k['id']}", json={**BACKUPS, "scope": "team"})
    await hq.http.post(f"/api/skills/{k['id']}/status", json={"status": "retired"})
    await hq.say(t["id"], "backups?")
    assert (await hq.wait_agent_replies(t["id"], 2))[1].startswith("skill tools: ")


async def test_matching_lists_only_relevant_skills_when_there_are_many(hq):
    for i in range(14):
        await hq.http.post("/api/skills", json={**BACKUPS, "name": f"filler_{i:02d}", "title": f"Filler {i}",
                                                "when_to_use": f"When asked about gardening topic {i}."})
    await hq.http.post("/api/skills", json=BACKUPS)
    a = await hq.agent(name="Duke", model="fake:worker")
    from app.runtime import load_agent
    got = await skills.relevant(load_agent(a["id"]), "did the proxmox backups work?")
    assert [k.name for k in got][0] == "check_pve_backups" and len(got) < 15


async def test_propose_mode_sends_proposals_for_review(hq, monkeypatch):
    from app import subagents
    sent = []

    async def fake_notify(e):
        sent.append(e)
        return True

    monkeypatch.setattr(subagents, "notify", fake_notify)
    await hq.start_worker()
    a = await hq.agent(name="Duke", model="fake:proposer")
    assert a["learning_mode"] == "propose"  # the default
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "check the backups")
    assert (await hq.wait_agent_replies(t["id"], 1))[0].startswith("pending: Sent to the user for review")
    assert (await hq.http.get("/api/skills")).json() == []
    [p] = (await hq.http.get("/api/skill-proposals?status=pending")).json()
    assert p["name"] == "check_pve_backups" and p["agent_name"] == "Duke" and "diff" not in p
    assert (await hq.http.get("/api/inbox/count")).json()["skills"] == 1
    assert [m for m in hq.messages(t["id"]) if m.meta.get("kind") == "skill_proposal"]
    assert sent[0]["type"] == "skill_proposal"
    r = await hq.http.post(f"/api/skill-proposals/{p['id']}/decide",
                           json={"approve": True, "title": "Check Proxmox backups (PBS)"})
    assert r.json()["status"] == "approved"
    [k] = (await hq.http.get("/api/skills")).json()
    assert k["title"] == "Check Proxmox backups (PBS)" and k["created_by"] == "tester"
    detail = (await hq.http.get(f"/api/skills/{k['id']}")).json()
    assert detail["versions"][0]["note"].startswith("proposed by Duke: I worked this out")
    again = await hq.http.post(f"/api/skill-proposals/{p['id']}/decide", json={"approve": False})
    assert again.status_code == 409


async def test_revision_proposals_show_a_diff_and_make_a_new_version(hq):
    await hq.start_worker()
    k = (await hq.http.post("/api/skills", json=BACKUPS)).json()
    a = await hq.agent(name="Duke", model="fake:reviser")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "backups again")
    await hq.wait_agent_replies(t["id"], 1)
    [p] = (await hq.http.get("/api/skill-proposals?status=pending")).json()
    assert p["skill_id"] == k["id"] and p["base_version"] == 1 and not p["stale"]
    assert "+2. Check the last job AND verify job." in p["diff"]
    await hq.http.post(f"/api/skill-proposals/{p['id']}/decide", json={"approve": True})
    k2 = (await hq.http.get(f"/api/skills/{k['id']}")).json()
    assert k2["version"] == 2 and "verify job" in k2["body"]
    # Roll back to version 1: a new version 3 with version 1's text.
    k3 = (await hq.http.post(f"/api/skills/{k['id']}/rollback", json={"version": 1})).json()
    assert k3["version"] == 3 and k3["body"] == BACKUPS["body"]
    assert k3["versions"][0]["note"] == "rolled back to version 1"


async def test_auto_and_off_learning_modes(hq):
    await hq.start_worker()
    a = await hq.agent(name="Duke", model="fake:proposer", learning_mode="auto")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "check the backups")
    assert (await hq.wait_agent_replies(t["id"], 1))[0] == "applied: Saved check_pve_backups (version 1)."
    assert [k["name"] for k in (await hq.http.get("/api/skills")).json()] == ["check_pve_backups"]
    [p] = (await hq.http.get("/api/skill-proposals")).json()
    assert p["status"] == "applied"

    b = await hq.agent(name="Scarlett", model="fake:proposer", learning_mode="off")
    t2 = await hq.thread(b["id"])
    await hq.say(t2["id"], "anything")
    assert await hq.wait_agent_replies(t2["id"], 1) == ["I can't propose skills."]


async def test_bad_skills_are_rejected(hq):
    bad = await hq.http.post("/api/skills", json={**BACKUPS, "name": "Check Backups!"})
    assert bad.status_code == 422
    await hq.http.post("/api/skills", json=BACKUPS)
    dup = await hq.http.post("/api/skills", json=BACKUPS)
    assert dup.status_code == 409
    nobody = await hq.http.post("/api/skills", json={**BACKUPS, "name": "mine", "scope": "agent"})
    assert nobody.status_code == 422


async def test_a_rejected_skills_note_reaches_the_agent_once(hq):
    await hq.start_worker()
    a = await hq.agent(name="Duke", model="fake:proposer")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "check the backups")
    await hq.wait_agent_replies(t["id"], 1)
    [p] = (await hq.http.get("/api/skill-proposals?status=pending")).json()
    r = await hq.http.post(f"/api/skill-proposals/{p['id']}/decide",
                           json={"approve": False, "note": "Check the verify job too, not just the backup."})
    assert r.json()["status"] == "rejected"

    # Proposing it again: refused, and the agent is given the note.
    await hq.say(t["id"], "check the backups")
    again = (await hq.wait_agent_replies(t["id"], 2))[1]
    assert again.startswith("refused: The user turned down a proposal for check_pve_backups.")
    assert "Check the verify job too, not just the backup." in again
    assert (await hq.http.get("/api/skill-proposals?status=pending")).json() == []

    # Told once: its reworked proposal goes to the user.
    await hq.say(t["id"], "check the backups")
    assert (await hq.wait_agent_replies(t["id"], 3))[2].startswith("pending: Sent to the user for review")


async def test_reflections_dont_bring_back_a_rejected_skill(hq):
    from app.runtime import load_agent
    a = await hq.agent(name="Duke", model="fake:worker")
    me = load_agent(a["id"])
    idea = dict(name=BACKUPS["name"], title=BACKUPS["title"], when_to_use=BACKUPS["when_to_use"],
                steps=BACKUPS["body"], reason="worked it out")
    got = await hq.runtime.submit_skill_proposal(me, **idea, thread_id=None, source="reflection")
    await hq.runtime.decide_skill_proposal(got["proposal_id"], False, note="Not needed.")
    for _ in range(2):
        got = await hq.runtime.submit_skill_proposal(me, **idea, thread_id=None, source="reflection")
        assert got["status"] == "refused" and "Not needed." in got["summary"]
    # The agent itself can still be told and rework it.
    got = await hq.runtime.submit_skill_proposal(me, **idea, thread_id=None)
    assert got["status"] == "refused"
    got = await hq.runtime.submit_skill_proposal(me, **idea, thread_id=None)
    assert got["status"] == "pending"


async def test_reflections_and_document_reviews_see_turned_down_skills(hq):
    from app import learning
    from app.runtime import load_agent
    a = await hq.agent(name="Duke", model="fake:worker")
    me = load_agent(a["id"])
    idea = dict(name=BACKUPS["name"], title=BACKUPS["title"], when_to_use=BACKUPS["when_to_use"],
                steps=BACKUPS["body"], reason="worked it out")
    assert learning.turned_down_text(me) == ""
    got = await hq.runtime.submit_skill_proposal(me, **idea, thread_id=None, source="reflection")
    await hq.runtime.decide_skill_proposal(got["proposal_id"], False, note="Check the verify job too.")
    text = learning.turned_down_text(me)
    assert "check_pve_backups: Check Proxmox backups. The user's note: Check the verify job too." in text
    # Another agent's own-only proposals stay private to it.
    other = load_agent((await hq.agent(name="Scarlett", model="fake:worker"))["id"])
    mine = await hq.runtime.submit_skill_proposal(other, **{**idea, "name": "scarletts_own"},
                                                  thread_id=None, only_for_me=True)
    await hq.runtime.decide_skill_proposal(mine["proposal_id"], False)
    assert "scarletts_own" not in learning.turned_down_text(me)
    assert "scarletts_own" in learning.turned_down_text(other)
    # Once a reworked proposal is approved, it's no longer a standing no.
    await hq.runtime.submit_skill_proposal(me, **idea, thread_id=None)  # told the note
    got = await hq.runtime.submit_skill_proposal(me, **idea, thread_id=None)
    await hq.runtime.decide_skill_proposal(got["proposal_id"], True)
    assert learning.turned_down_text(me) == ""


async def test_turning_down_a_skill_review_change_doesnt_block_agents(hq):
    from datetime import datetime, timezone

    from app.models import SkillProposal
    from app.runtime import load_agent
    k = (await hq.http.post("/api/skills", json=BACKUPS)).json()
    with db.session() as s:
        s.add(SkillProposal(skill_id=k["id"], name=k["name"], title=k["title"], body=k["body"],
                            source="curator", action="archive", agent_id="", agent_name="Skill review",
                            base_version=1, status="rejected", note="Keep it.",
                            decided_at=datetime.now(timezone.utc)))
        s.commit()
    me = load_agent((await hq.agent(name="Duke", model="fake:worker"))["id"])
    got = await hq.runtime.submit_skill_proposal(
        me, name=k["name"], title=k["title"], when_to_use=k["when_to_use"],
        steps=k["body"] + "\n4. Check the verify job.", reason="better", revise=k["name"], thread_id=None)
    assert got["status"] == "pending"
    assert skills.turned_down(me) == []


async def test_only_skills_that_fit_are_listed(hq, embed_server):  # noqa: F811
    """With a model that scores everything around 0.5, the old 0.3 cut listed the closest
    eight skills for any task. Now a task no skill is about lists none, however few there are."""
    from app.runtime import load_agent

    from .test_memory import BIASED, use_embeddings

    await use_embeddings(hq, embed_server, model=BIASED)
    await hq.http.post("/api/skills", json=BACKUPS)
    await hq.http.post("/api/skills", json={**BACKUPS, "name": "patch_opnsense", "title": "Patch OPNsense",
                                            "when_to_use": "When the firewall needs a firmware update."})
    agent = load_agent((await hq.agent(name="Duke", model="fake:worker"))["id"])
    assert await skills.relevant(agent, "hi") == []
    assert await skills.relevant(agent, "List the open Zabbix problems.") == []
    assert [k.name for k in await skills.relevant(agent, "did last night's Proxmox backups work?")] == \
        ["check_pve_backups"]
