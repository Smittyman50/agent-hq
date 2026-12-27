"""Voice mode: updates while an agent works, and "how's it going?" (app/spoken_updates.py)."""

from __future__ import annotations

import asyncio
import time

import pytest
from pydantic_ai import ModelResponse, TextPart
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.function import DeltaToolCall, FunctionModel
from sqlmodel import select

from app import db, huddles, live_reply, memory, nextactions, skills, spoken_updates as su, steering
from app.llm import register_model_factory
from app.models import Job, JobKind, JobStatus, Role, Skill, Thread, ToolApproval
from app.runtime import RunDeps, load_agent

from .conftest import _naming_the_chat, _tool_returns


@pytest.mark.parametrize("text", [
    "How's it going?", "how’s it going", "Hey Duke, how's it going?", "So how is Scarlett doing?", "How's that coming along?",
    "Any progress?", "Any luck yet?", "Are you still there?", "Is she done yet?", "What's the status?", "Status update.",
    "Give me an update, please.", "Can you give me a quick update?", "What's taking so long?", "What are you doing right now?",
    "What's Scarlett working on?", "How much longer?", "How long will it take?", "How far along are you?",
    "How's Snake Eyes doing with that?", "Are you almost done, Duke?",
])
def test_asking_how_it_goes(text):
    assert su.asks(text, ["Duke", "Scarlett", "Snake Eyes"])


@pytest.mark.parametrize("text", [
    "", "How's it going with the backup server?", "How's Hi-Tech doing?", "How's the weather looking?", "Stop.",
    "How's it going? Check gitgard too.", "What's the status of the backup?", "Update the server.", "Never mind.",
    "Is it done on both servers?", "Tell Scarlett to hurry.", "What's happening in Ukraine?", "How long is the list?",
])
def test_anything_more_is_for_the_agent(text):
    assert not su.asks(text, ["Duke", "Scarlett", "Snake Eyes"])


def test_what_it_says():
    D, P = su.Doing, su.Progress
    assert P(D()).say() == "I'm still thinking about it."
    assert P(D(tool="searching the web", worked=True)).say() == "I'm searching the web."
    step = D("Scarlett", step=2, steps=4, title="check the backup logs")
    assert P(D(), [step]).say() == "Scarlett is on step 2 of 4: check the backup logs."
    assert P(D(), [step], seconds=125).say(again=True) == "Scarlett is still on step 2 of 4. It's been about 2 minutes."
    assert P(D(), [step], seconds=61).say(long=True).endswith("It's been about a minute.")
    two = P(D(), [D("Snake Eyes")], [("j1", "Scarlett", True)])
    assert two.say() == "Scarlett is done. Snake Eyes is still working on it."
    assert two.say(told={"j1"}) == "Snake Eyes is still working on it."
    assert P(D(), [], [("j1", "Scarlett", True)]).say() == "Scarlett is done. I'm putting the answer together."
    assert P(D(), [], [("j1", "Scarlett", False)]).say().startswith("Scarlett couldn't finish.")
    # What waits for you comes first, and a crowd is counted.
    many = P(D(), [D("A"), D("B"), D("C"), D("Lifeline", approval=True)]).say()
    assert many == "Lifeline is waiting for your approval in the chat. A is still working on it. 2 more are working too."
    assert D("Scarlett", waits_for=["A", "B"]).say() == "Scarlett is waiting for A and B."
    # Another tool isn't news; another step is.
    assert D("S", tool="reading files").news() == D("S").news() != D("S", step=1, steps=2).news()
    assert su._title("**Check** `gitgard`'s logs.") == "check gitgard's logs" and su._title("NAS check") == "NAS check"


async def test_where_the_work_is(hq):
    duke = await hq.agent(name="Duke", model="fake:worker")
    scarlett = await hq.agent(name="Scarlett", model="fake:worker")
    t = await hq.thread(duke["id"])
    turn = Job(kind=JobKind.turn, origin_thread_id=t["id"], assignee_agent_id=duke["id"], task="x", status=JobStatus.running)
    task = Job(origin_thread_id=t["id"], assignee_agent_id=scarlett["id"], parent_job_id=turn.id, task="y", status=JobStatus.running)
    deeper = Job(origin_thread_id=t["id"], assignee_agent_id=duke["id"], parent_job_id=task.id, task="z", status=JobStatus.queued)
    plan = {"job_id": task.id, "thread_id": t["id"], "status": "working", "steps": [
        {"n": 1, "title": "Look", "status": "done"}, {"n": 2, "title": "Old", "status": "replaced"},
        {"n": 3, "title": "Check the logs.", "status": "running"}]}
    with db.session() as s:
        s.add(turn)
        s.commit()
        s.add(task)
        s.commit()
        s.refresh(turn), s.refresh(task)
    await nextactions.save(hq.broker.r, plan)
    p = await su.look(hq.broker.r, turn)
    assert p.say() == "Scarlett is on step 2 of 2: check the logs."
    with db.session() as s:
        s.add(deeper)
        s.add(ToolApproval(agent_id=scarlett["id"], thread_id=t["id"], job_id=task.id, server_id="s", tool="restart"))
        s.commit()
    p = await su.look(hq.broker.r, turn)
    assert p.others[0].waits_for == ["Duke"]
    assert p.say() == "Scarlett is waiting for your approval in the chat."


async def test_a_turn_that_takes_a_while(hq, monkeypatch):
    monkeypatch.setattr(live_reply, "EVERY", 0)
    for name, value in (("TICK", 0.02), ("FIRST", 0), ("NEWS", 0), ("SAME", 60)):
        monkeypatch.setattr(su, name, value)
    finish, begun = asyncio.Event(), asyncio.Event()
    prompts: list[str] = []

    async def lead(messages, info):
        prompts.append(str(messages[-1].parts))
        if not _tool_returns(messages):
            yield "I'll ask Scarlett."
            yield {0: DeltaToolCall(name="delegate", json_args='{"agent_name": "Scarlett", "task": "Look"}', tool_call_id="c1")}
            return
        yield "All is well."

    async def plain(messages, info):
        return ModelResponse(parts=[TextPart("Servers" if _naming_the_chat(messages) else "plain")])

    async def slow(messages, info):
        begun.set()
        await finish.wait()
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, {"status": "done", "summary": "ok", "details": ""})])

    register_model_factory("lead", lambda n: FunctionModel(plain, stream_function=lead, model_name=n))
    register_model_factory("slow", lambda n: FunctionModel(slow, model_name=n))
    await hq.agent(name="Scarlett", model="slow:x", next_actions="off")
    duke = await hq.agent(name="Duke", model="lead:x", delegates=["*"])
    t = await hq.thread(duke["id"])
    await hq.start_worker()
    seen: list[dict] = []

    async def page():
        async for ev in hq.broker.events(t["id"]):
            seen.append(ev)
    watching = asyncio.create_task(page())

    async def until(there):
        end = time.monotonic() + 10
        while not there():
            assert time.monotonic() < end, [e for e in seen if e["type"] in ("reply_say", "say_update", "reply_waits")]
            await asyncio.sleep(0.02)

    updates = lambda: [e for e in seen if e["type"] == "say_update"]  # noqa: E731
    ask = lambda text, **kw: hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": text, **kw})  # noqa: E731
    try:
        assert (await ask("How are my servers?", voice=True)).status_code == 202
        await until(begun.is_set)
        # What it said is over (about a second for this sentence), then it says who is at work.
        await until(lambda: any("Scarlett is still working on it." == e["text"] for e in updates()))
        kinds = [e["type"] for e in seen if e["type"] in ("reply_say", "reply_waits")]
        assert kinds == ["reply_say", "reply_waits"]
        assert "answer" not in updates()[0] and "voice" in updates()[0]
        n = len(updates())
        await asyncio.sleep(0.3)
        assert len(updates()) == n  # nothing new: it keeps quiet

        # Asked: an answer at once, and the agent isn't given the question.
        r = await ask("How's it going, Duke?", voice=True)
        assert r.status_code == 202
        await until(lambda: any(e.get("answer") for e in updates()))
        said = hq.messages(t["id"])
        assert [m.content for m in said if m.role in (Role.user, Role.agent)][-2:] == ["How's it going, Duke?", "Scarlett is still working on it."]
        assert said[-1].meta == {"kind": "progress", "voice": True}
        turn = next(j for j in hq.jobs() if j.kind == JobKind.turn)
        assert not steering.waiting(turn.id) and not await hq.broker.interrupt_requested(turn.id)
        assert len(hq.jobs()) == 2
        # Typed, or with more in it, it's a message for the agent as before.
        await ask("How's it going?")
        assert steering.waiting(turn.id)

        finish.set()
        await until(lambda: any(e.get("done") for e in seen))
        await hq.wait_agent_replies(t["id"], 2)
        assert hq.messages(t["id"])[-1].content == "All is well."
        n = len(updates())
        await asyncio.sleep(0.2)
        assert len(updates()) == n  # it stops with the turn
        assert not any("Duke?" in p for p in prompts)
        # Nobody is working: it's an ordinary message.
        assert await hq.runtime.answer_progress(t["id"], "How's it going?") is None
        # In a huddle, such an answer isn't taken for the agent's last turn.
        await hq.runtime.save_message(t["id"], Role.user, "And gitgard?")
        await hq.runtime.save_message(t["id"], Role.agent, "I'm reading files.", agent_id=duke["id"], kind="progress")
        with db.session() as s:
            thread = s.get(Thread, t["id"])
        assert "And gitgard?" in huddles.catch_up(thread, duke["id"])
    finally:
        finish.set()
        watching.cancel()


async def test_nothing_is_said_just_before_the_answer(monkeypatch):
    for name, value in (("TICK", 0.01), ("FIRST", 0.05)):
        monkeypatch.setattr(su, name, value)
    said: list[str] = []
    p = su.Progress(su.Doing(), [], [("j1", "Scarlett", True)], back=0.01)

    async def look(r, job):
        return p

    async def send(broker, job, agent, text):
        said.append(text)

    class Broker:
        r = None

        async def try_cooldown(self, key, seconds):
            return True
    monkeypatch.setattr(su, "look", look)
    monkeypatch.setattr(su, "send", send)
    job = Job(origin_thread_id="t", assignee_agent_id="a", task="x")
    task = asyncio.create_task(su.keep_posted(Broker(), job, None, lambda: 0.0))
    try:
        await asyncio.sleep(0.2)
        assert not said
        p.back = 1
        await asyncio.sleep(0.1)
        assert said == ["Scarlett is done. I'm putting the answer together."]
    finally:
        task.cancel()


async def test_typed_work_gets_no_updates(hq, monkeypatch):
    for name, value in (("TICK", 0.01), ("FIRST", 0)):
        monkeypatch.setattr(su, name, value)
    said: list = []

    async def send(*a, **kw):
        said.append(a)
    monkeypatch.setattr(su, "send", send)
    a = await hq.agent(name="Duke", model="fake:worker")
    t = await hq.thread(a["id"])
    await hq.start_worker()
    await hq.say(t["id"], "Hello")
    await hq.wait_agent_replies(t["id"], 1)
    assert not said


# --------------------------------------------------------------------------- when an agent needs you


def test_what_it_wants_to_do():
    assert su.wants("restart_service", "lab-ops", {"service": "backup", "host": "primus", "force": True}) \
        == "restart service on lab ops: service backup, host primus"
    # A command is on the card: what's heard isn't enough to judge it by. Nor are long texts, or secrets.
    assert su.wants("run_shell", "workbench-1", {"command": "rm -rf /tmp/x"}) == "run a command on workbench 1"
    assert su.wants("publish", "mqtt", {"payload": "x" * 60, "password": "hunter2", "topic": "home/lamp"}) == "publish on mqtt: topic home/lamp"
    assert su.wants("reboot", "", None) == "reboot"


@pytest.mark.parametrize(("text", "said"), [
    ("Yes.", True), ("Yes, go ahead.", True), ("Okay, approve it please.", True), ("No, don't do that.", True), ("Approved, Lifeline!", True),
    ("Deny it.", True), ("Duke, yes", True), ("Thanks.", False), ("Yes, but only on primus.", False), ("Stop.", False), ("No, use the other host.", False),
    ("How's it going?", False), ("", False),
])
def test_a_yes_or_no_and_nothing_else(text, said):
    assert su.decides(text, ["Lifeline", "Duke"]) is said


async def test_an_approval_is_said_and_never_given_by_voice(hq):
    duke = await hq.agent(name="Duke", model="fake:worker")
    lifeline = await hq.agent(name="Lifeline", model="fake:worker")
    t = await hq.thread(duke["id"])
    turn = Job(kind=JobKind.turn, origin_thread_id=t["id"], assignee_agent_id=duke["id"], task="x", status=JobStatus.running)
    task = Job(origin_thread_id=t["id"], assignee_agent_id=lifeline["id"], parent_job_id=turn.id, task="y", status=JobStatus.running)
    with db.session() as s:
        s.add(turn)
        s.commit()
        s.add(task)
        s.commit()
        s.refresh(turn), s.refresh(task)
    seen: list[dict] = []

    async def page():
        async for ev in hq.broker.events(t["id"]):
            seen.append(ev)
    watching = asyncio.create_task(page())

    async def said(n: int) -> dict:
        for _ in range(250):
            got = [e for e in seen if e["type"] == "say_update"]
            if len(got) >= n:
                return got[n - 1]
            await asyncio.sleep(0.02)
        raise AssertionError(seen)

    def pending():
        with db.session() as s:
            return [a.status for a in s.exec(select(ToolApproval)).all()]

    deps = RunDeps(thread_id=t["id"], agent_id=lifeline["id"], depth=1, chain=[], job_id=task.id)
    asking = asyncio.create_task(hq.runtime.ask_approval(deps, "srv", "lab-ops", "restart_service", {"service": "backup"}))
    try:
        ev = await said(1)
        assert ev["text"] == "Lifeline here. I need your OK to restart service on lab ops: service backup. The card is in the chat."
        assert ev["ask"] is True and ev["agent_id"] == lifeline["id"]
        assert not await hq.broker.try_cooldown(f"say_update:{t['id']}", 1)  # no update right on top of it
        r = await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": "Yes, go ahead.", "voice": True})
        assert r.status_code == 202
        ev = await said(2)
        assert ev["answer"] and ev["text"].startswith("I can't take that by voice.")
        assert pending() == ["pending"] and not steering.waiting(turn.id) and not asking.done()
        # Anything else is a message for the agent, and so is a typed yes.
        await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": "Yes, but only on primus.", "voice": True})
        await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": "Yes"})
        assert len(steering._rows(turn.id, steering.WAITING)) == 2 and pending() == ["pending"]
    finally:
        asking.cancel()
        watching.cancel()
        await asyncio.gather(asking, watching, return_exceptions=True)


async def test_what_questions_are_compared_with_is_ready_before_the_first(hq, monkeypatch):
    asked: list[list[str]] = []

    async def embed(texts, *, is_query=False, cfg=None):
        asked.append(list(texts))
        if len(asked) == 1:
            raise OSError("still starting")
        return [[1.0, 0.0] for _ in texts], "m"
    monkeypatch.setattr(memory, "embed_texts", embed)
    monkeypatch.setattr(memory, "_probe_vectors", {})
    monkeypatch.setattr(skills, "_vec_cache", {})
    with db.session() as s:
        s.add(Skill(name="backups", title="Backups", when_to_use="a backup failed", body="x"))
        s.add(Skill(name="old", title="Old", when_to_use="never", body="x", status="archived"))
        s.commit()
    await skills.warm(wait=0)
    assert asked[2] == memory.NOISE_PROBES and asked[3] == ["Backups. a backup failed"]
    agent = await hq.agent(name="Duke", model="fake:worker")
    n = len(asked)
    await skills.relevant(load_agent(agent["id"]), "is the backup fine?")
    assert asked[n:] == [["is the backup fine?"]]  # the question alone
