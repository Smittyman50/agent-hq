"""Long-term memory: search, scopes, lifecycle, recall, capture, tools, tidy-up, re-embed.
Core search/lifecycle tests also run on Postgres + pgvector (via PGlite) when available."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import shutil
import socket
import subprocess
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, Request
from pydantic_ai import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo

from app import db, memory
from app.config import reload_settings

from .conftest import SCRIPTS, _instructions, _last_prompt, _tool_returns

EMBED_INPUTS: list[str] = []


def fake_vector(text: str, dims: int = 256) -> list[float]:
    v = [0.0] * dims
    for w in re.findall(r"[a-z0-9]+", text.lower().split(": ", 1)[-1]):
        h = int(hashlib.md5(w.encode()).hexdigest(), 16)
        v[h % dims] += 1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


BIASED = "biased-embed"


def biased_vector(text: str) -> list[float]:
    """Like a real embedding model: every pair of texts scores about 0.5 even with no words in
    common (nomic-embed-text gives unrelated text 0.45 to 0.6), and shared words add to that."""
    return [0.7] + [0.714 * x for x in fake_vector(text)]


def embed_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/tags")
    def tags():
        return {"models": [{"name": "nomic-embed-text", "details": {}}]}

    @app.post("/api/embed")
    async def embed(req: Request):
        body = await req.json()
        EMBED_INPUTS.extend(body["input"])
        vec = biased_vector if body.get("model") == BIASED else fake_vector
        return {"embeddings": [vec(t) for t in body["input"]]}

    return app


def _port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def embed_server():
    port = _port()
    server = uvicorn.Server(uvicorn.Config(embed_app(), host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True


async def use_embeddings(hq, url, model="nomic-embed-text"):
    p = (await hq.http.post("/api/providers", json={"name": "Ollama", "kind": "ollama", "base_url": url})).json()
    r = await hq.http.put("/api/memory/settings", json={"embedding_provider_id": p["id"], "embedding_model": model})
    assert r.status_code == 200
    return p


async def remember(hq, text, **kw):
    r = await hq.http.post("/api/memory", json={"text": text, **kw})
    assert r.status_code == 201, r.text
    return r.json()


async def search(hq, q, **params):
    return (await hq.http.get("/api/memory", params={"query": q, **params})).json()


SEED = ["pve1 root disk reached 95% because old PBS snapshots piled up; pruning them fixed it",
        "OPNsense WAN gateway alerts are usually the ISP; ignore unless they last over 10 minutes",
        "Mike prefers reports as short bullet lists with the action needed first"]


# --------------------------------------------------------------------------- search & lifecycle


async def _search_and_lifecycle(hq):
    for t in SEED:
        await remember(hq, t)
    hits = await search(hq, "pve1 disk full")
    assert hits[0]["text"].startswith("pve1 root disk")
    hits = await search(hq, "how should I format a report for Mike?")
    assert hits[0]["text"].startswith("Mike prefers")

    # Retire hides it; include_retired shows it with the reason.
    mid = (await search(hq, "WAN gateway"))[0]["id"]
    await hq.http.post(f"/api/memory/{mid}/retire", json={"reason": "switched ISP"})
    assert all(h["id"] != mid for h in await search(hq, "WAN gateway"))
    old = [h for h in await search(hq, "WAN gateway", include_retired=True) if h["id"] == mid][0]
    assert old["invalidated_reason"] == "switched ISP"
    await hq.http.post(f"/api/memory/{mid}/restore")
    assert (await search(hq, "WAN gateway"))[0]["id"] == mid

    # Supersede: new memory replaces old; old points to new.
    pve = (await search(hq, "pve1 disk"))[0]["id"]
    new = await remember(hq, "pve1 root disk was expanded to 512 GB on 2026-11-06", supersedes=pve)
    assert (await search(hq, "pve1 disk"))[0]["id"] == new["id"]
    retired = [h for h in await search(hq, "pve1 disk", include_retired=True) if h["id"] == pve][0]
    assert retired["superseded_by"] == new["id"]


async def test_keyword_search_without_embeddings(hq):
    await _search_and_lifecycle(hq)


async def test_vector_search_with_embeddings_and_prefixes(hq, embed_server):
    EMBED_INPUTS.clear()
    await use_embeddings(hq, embed_server)
    await _search_and_lifecycle(hq)
    assert any(i.startswith("search_document: ") for i in EMBED_INPUTS)
    assert any(i.startswith("search_query: ") for i in EMBED_INPUTS)
    assert all(m["embedded"] for m in (await hq.http.get("/api/memory")).json())


async def test_scopes(hq, embed_server):
    await use_embeddings(hq, embed_server)
    a = await hq.agent(name="A", model="fake:worker")
    b = await hq.agent(name="B", model="fake:worker")
    await remember(hq, "A's private note: the lab VPN key lives in vault path kv/vpn", scope="agent", agent_id=a["id"])
    await remember(hq, "Team note: the lab VPN uses WireGuard on port 51820")
    for_a = await memory.search("lab VPN", agent_id=a["id"])
    for_b = await memory.search("lab VPN", agent_id=b["id"])
    assert len(for_a) == 2 and len(for_b) == 1 and for_b[0].memory.text.startswith("Team note")


# --------------------------------------------------------------------------- runtime


def mem_echo(messages, info: AgentInfo) -> ModelResponse:
    ins = _instructions(messages)
    recalled = re.findall(r"^- \[\w+ · [\d-]+ · \w+ · \w+ · [^\]]+\] (.+)$", ins, re.M)
    has_tools = {"remember", "recall", "forget", "confirm"} <= {t.name for t in info.function_tools}
    return ModelResponse(parts=[TextPart(json.dumps({"recalled": recalled, "tools": has_tools}))])


def rememberer(messages, info: AgentInfo) -> ModelResponse:
    returns = _tool_returns(messages)
    if not returns:
        return ModelResponse(parts=[ToolCallPart("remember", {
            "text": "rewind's PBS datastore is named TrueNAS", "kind": "fact"})])
    if returns[0].tool_name == "remember":
        mid = returns[0].content["saved"]
        return ModelResponse(parts=[ToolCallPart("forget", {"memory_id": mid, "reason": "testing forget"})])
    return ModelResponse(parts=[TextPart("done")])


def tidier(messages, info: AgentInfo) -> ModelResponse:
    ids = re.findall(r"id=(\w+)", _last_prompt(messages))
    return ModelResponse(parts=[TextPart(json.dumps({"actions": [
        {"type": "merge", "ids": ids, "text": "pve1 backups: nightly at 02:00 to PBS on rewind (merged)"}]}))])


def greedy_tidier(messages, info: AgentInfo) -> ModelResponse:
    ids = re.findall(r"id=(\w+)", _last_prompt(messages))
    return ModelResponse(parts=[TextPart(json.dumps({"actions": [
        {"type": "merge", "ids": ids, "text": "Lab procedures: " + "check backups, GPUs, deploys and reports; " * 20}]}))])


SCRIPTS.update({"mem-echo": mem_echo, "rememberer": rememberer, "tidier": tidier,
                "greedy-tidier": greedy_tidier})


async def test_recall_is_injected_into_instructions(hq, embed_server):
    await hq.start_worker()
    await use_embeddings(hq, embed_server)
    for t in SEED:
        await remember(hq, t)
    a = await hq.agent(name="Ops", model="fake:mem-echo")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "Is pve1 disk filling up again?")
    reply = json.loads((await hq.wait_agent_replies(t["id"], 1))[0])
    assert reply["tools"] and reply["recalled"][0].startswith("pve1 root disk")

    # Per-agent switch turns it all off.
    a["memory_enabled"] = False
    await hq.http.put(f"/api/agents/{a['id']}", json=a)
    await hq.say(t["id"], "Is pve1 disk filling up again?")
    reply = json.loads((await hq.wait_agent_replies(t["id"], 2))[1])
    assert reply == {"recalled": [], "tools": False}


async def test_delegation_results_are_not_captured_by_default(hq):
    await hq.start_worker()
    w = await hq.agent(name="Scout", description="research", model="fake:worker")
    b = await hq.agent(name="Chief", model="fake:boss", delegates=[w["id"]])
    t = await hq.thread(b["id"])
    await hq.say(t["id"], "check the RSS feeds")
    await hq.wait_agent_replies(t["id"], 1)
    assert (await hq.http.get("/api/memory/settings")).json()["capture_delegations"] is False
    assert not [m for m in (await hq.http.get("/api/memory")).json() if m["source"] == "auto:delegation"]


async def test_delegation_results_are_captured_once(hq):
    await hq.http.put("/api/memory/settings", json={"capture_delegations": True})
    await hq.start_worker()
    w = await hq.agent(name="Scout", description="research", model="fake:worker")
    b = await hq.agent(name="Chief", model="fake:boss", delegates=[w["id"]])
    t = await hq.thread(b["id"])
    for n in (1, 2):
        await hq.say(t["id"], "check the RSS feeds")
        await hq.wait_agent_replies(t["id"], n)
    mems = (await hq.http.get("/api/memory")).json()
    captured = [m for m in mems if m["source"] == "auto:delegation"]
    assert len(captured) == 1 and captured[0]["times_seen"] == 2  # second time confirmed, not duplicated
    text = captured[0]["text"]
    assert text.startswith("Scout did a delegated task: Please handle: check the RSS feeds")
    assert "Outcome (done): Worker finished" in text and "\n" not in text and len(text) < 420


async def test_failed_delegations_are_not_captured(hq):
    # A failure ("I can't browse" with a tool server missing) recalled next time would teach
    # the agent to give up again, so only completed work becomes memory.
    await hq.http.put("/api/memory/settings", json={"capture_delegations": True})
    await hq.start_worker()
    w = await hq.agent(name="Snake Eyes", description="browses", model="fake:broken")
    b = await hq.agent(name="Duke", model="fake:boss", delegates=[w["id"]])
    t = await hq.thread(b["id"])
    await hq.say(t["id"], "open CNN")
    await hq.wait_agent_replies(t["id"], 1)
    assert not [m for m in (await hq.http.get("/api/memory")).json() if m["source"] == "auto:delegation"]


async def test_mqtt_events_are_captured(hq):
    await hq.start_worker()
    a = await hq.agent(name="Watcher", model="fake:alert")
    await hq.http.post("/api/subscriptions", json={"name": "alerts", "topic_filter": "homelab/#",
                                                   "agent_id": a["id"], "min_interval_seconds": 0})
    await hq.http.post("/api/subscriptions/test", json={"topic": "homelab/ups", "payload": "on battery"})
    thread = (await hq.http.get("/api/subscriptions")).json()[0]["thread_id"]
    await hq.wait_agent_replies(thread, 1)
    [m] = [m for m in (await hq.http.get("/api/memory")).json() if m["source"] == "auto:event"]
    assert "homelab/ups" in m["text"] and "on battery" in m["text"] and "Handled event" in m["text"]


async def test_agent_memory_tools(hq):
    await hq.start_worker()
    a = await hq.agent(name="Keeper", model="fake:rememberer")
    t = await hq.thread(a["id"])
    await hq.say(t["id"], "note the datastore name")
    await hq.wait_agent_replies(t["id"], 1)
    [m] = (await hq.http.get("/api/memory", params={"include_retired": True})).json()
    assert m["source"] == "agent" and m["created_by"] == a["id"]
    assert m["invalidated_reason"] == "testing forget"


# --------------------------------------------------------------------------- maintenance


async def _tidy_without_model(hq):
    await remember(hq, "pve1 backups run nightly at 02:00 to PBS on rewind")
    newer = await remember(hq, "pve1 backups run nightly at 02:00 to the PBS on rewind")
    report = (await hq.http.post("/api/memory/tidy")).json()
    assert report["retired"] == 1 and not report["model_used"]
    live = (await hq.http.get("/api/memory")).json()
    assert [m["id"] for m in live] == [newer["id"]]


async def test_tidy_dedupes_without_a_model(hq, embed_server):
    await use_embeddings(hq, embed_server)
    await _tidy_without_model(hq)


async def test_tidy_groups_team_memories_from_different_conversations(hq, embed_server):
    """Captured team memories record the conversation they came from; that mustn't stop
    the tidy-up from comparing them. Conversation-scoped ones stay apart."""
    from app import memory

    await use_embeddings(hq, embed_server)
    a = await hq.agent(name="Duke", model="fake:worker")
    t1, t2 = await hq.thread(a["id"]), await hq.thread(a["id"])
    text = "Snake Eyes was asked about Optimus Prime's gun on Wikipedia"
    await memory.add(text, kind="incident", scope="team", thread_id=t1["id"])
    newer = await memory.add(text + " page", kind="incident", scope="team", thread_id=t2["id"])
    await memory.add("thread note about pve1 backups", scope="thread", thread_id=t1["id"])
    await memory.add("thread note about pve1 backups.", scope="thread", thread_id=t2["id"])
    report = (await hq.http.post("/api/memory/tidy")).json()
    assert report["groups"] == 1 and report["retired"] == 1
    live = {m["id"] for m in (await hq.http.get("/api/memory")).json()}
    assert newer.id in live and len(live) == 3


async def test_tidy_merges_with_a_model(hq, embed_server):
    await use_embeddings(hq, embed_server)
    # The fake bag-of-words embeddings are crude, so loosen "related" for this test.
    await hq.http.put("/api/memory/settings", json={"tidy_model": "fake:tidier", "related_threshold": 0.3})
    await remember(hq, "pve1 backups run nightly at 02:00")
    await remember(hq, "pve1 backups go to the PBS server rewind")
    report = (await hq.http.post("/api/memory/tidy")).json()
    assert report["merged"] == 1 and report["model_used"]
    [m] = (await hq.http.get("/api/memory")).json()
    assert m["text"].endswith("(merged)") and m["source"] == "tidy"


async def test_tidy_wont_run_different_subjects_together(hq, embed_server):
    """A merge into one long catch-all memory is skipped: such a memory matches every question
    a little, so it would come up all the time."""
    await use_embeddings(hq, embed_server)
    await hq.http.put("/api/memory/settings", json={"tidy_model": "fake:greedy-tidier", "related_threshold": 0.3})
    await remember(hq, "pve1 backups run nightly at 02:00")
    await remember(hq, "pve1 backups go to the PBS server rewind")
    report = (await hq.http.post("/api/memory/tidy")).json()
    assert report["merged"] == 0 and report["skipped"] == 1
    assert len((await hq.http.get("/api/memory")).json()) == 2


# --------------------------------------------------------------------------- recall relevance


def test_strong_match_needs_telling_words_or_an_identifier():
    t = memory.tokens
    assert memory.strong_match(t("Is pve1 down?"), t("pve1 root disk filled up"))
    assert memory.strong_match(t("check 10.0.0.5"), t("10.0.0.5 is the NAS"))
    assert memory.strong_match(t("backups on the datastore"), t("backups go to the PBS datastore"))
    assert not memory.strong_match(t("List the open Zabbix problems"), t("Open WebUI is open source"))
    assert not memory.strong_match(t("run a log search for the last hour"), t("run it again in the last hour"))


def test_relevance_and_closeness_rules():
    assert memory.relevant(0.20, False, 0.15) and not memory.relevant(0.10, False, 0.15)
    assert memory.relevant(0.08, True, 0.15) and not memory.relevant(0.05, True, 0.15)
    assert memory.relevant(None, True, 0.15) and not memory.relevant(None, False, 0.15)
    hits = [memory.Hit(None, 1, margin=0.34), memory.Hit(None, 1, margin=0.30),
            memory.Hit(None, 1, margin=0.19), memory.Hit(None, 1, margin=0.17, strong=True)]
    assert [h.margin for h in memory.keep_close(hits)] == [0.34, 0.30, 0.17]


async def _agent_def(agent_id):
    from app.models import AgentDef

    with db.session() as s:
        return s.get(AgentDef, agent_id)


async def test_recall_skips_memories_that_only_resemble_the_question(hq, embed_server):
    """With a model that scores everything around 0.5, the old threshold recalled the six least
    unrelated memories for any question. Now an unrelated question recalls nothing, and a
    related one only what fits."""
    await use_embeddings(hq, embed_server, model=BIASED)
    for t in SEED + ["Basalt is the inference backend on einstein; the deploy bundle has a validator",
                     "The homelab-diagram tests must pin DISCOVERY_DB to an empty temp file"]:
        await remember(hq, t)
    agent = await _agent_def((await hq.agent(name="Breaker", model="fake:mem-echo"))["id"])

    for question in ["List the open Zabbix problems.", "hi", "thanks!"]:
        assert await memory.recall_for(agent, question, None) == "", question
        assert await memory.search(question, agent_id=agent.id, min_score=0.25), "plain search still ranks"

    block = await memory.recall_for(agent, "Is pve1 disk filling up again?", None)
    assert "pve1 root disk" in block and block.count("\n- [") == 1
    block = await memory.recall_for(agent, "how do I validate the Basalt deploy bundle", None)
    assert "Basalt" in block and "pve1" not in block and "DISCOVERY_DB" not in block


async def test_reembed_after_choosing_a_model(hq, embed_server):
    for t in SEED:
        await remember(hq, t)
    assert not any(m["embedded"] for m in (await hq.http.get("/api/memory")).json())
    p = (await hq.http.post("/api/providers", json={"name": "O", "kind": "ollama", "base_url": embed_server})).json()
    await memory.reembed()  # nothing configured yet
    memory.save_settings({"embedding_provider_id": p["id"], "embedding_model": "nomic-embed-text"})
    assert await memory.reembed() == {"embedded": 3, "missing": 3, "total": 3, "model": "nomic-embed-text"}
    stats = (await hq.http.get("/api/memory/stats")).json()
    assert stats["embedded_with_current_model"] == 3
    # Asked again, there's nothing left to do, and it says so rather than "embedded 0".
    r = (await hq.http.post("/api/memory/reembed")).json()
    assert r == {"embedded": 0, "missing": 0, "total": 3, "model": "nomic-embed-text"}


async def test_reembed_says_why_it_stopped(hq, embed_server):
    for t in SEED:
        await remember(hq, t)
    p = (await hq.http.post("/api/providers", json={"name": "O", "kind": "ollama", "base_url": embed_server})).json()
    memory.save_settings({"embedding_provider_id": p["id"], "embedding_model": "nomic-embed-text"})
    await hq.http.put(f"/api/providers/{p['id']}", json={**p, "enabled": False})
    r = await memory.reembed()
    assert (r["embedded"], r["missing"]) == (0, 3) and "turned off" in r["reason"]


# --------------------------------------------------------------------------- Postgres + pgvector


@pytest.fixture(scope="module")
def pglite_url(tmp_path_factory):
    """Postgres + pgvector via PGlite (WebAssembly Postgres) speaking the wire protocol."""
    npm, node = shutil.which("npm"), shutil.which("node")
    if not npm or not node:
        pytest.skip("node/npm not installed")
    d = tmp_path_factory.mktemp("pglite")
    r = subprocess.run([npm, "install", "--prefix", str(d), "--no-audit", "--no-fund",
                        # Pinned: a set published to work together. (pglite-socket 0.2.19 and
                        # pglite-pgvector 0.0.17 need pglite 0.5.16, which was never published.)
                        "@electric-sql/pglite@0.5.15", "@electric-sql/pglite-socket@0.2.18",
                        "@electric-sql/pglite-pgvector@0.0.16"],
                       capture_output=True, timeout=300)
    server = d / "node_modules/@electric-sql/pglite-socket/dist/scripts/server.js"
    if r.returncode != 0 or not server.exists():
        pytest.skip("could not install PGlite (offline?)")
    port = _port()
    proc = subprocess.Popen([node, str(server), "-p", str(port), "-e", "@electric-sql/pglite-pgvector:vector",
                             "-m", "12"], cwd=d, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    import psycopg
    for _ in range(120):
        try:
            psycopg.connect(f"postgresql://postgres@127.0.0.1:{port}/postgres").close()
            break
        except Exception:
            time.sleep(0.5)
    else:
        proc.terminate()
        pytest.skip("PGlite with pgvector did not start")
    yield f"postgresql://postgres@127.0.0.1:{port}/postgres"
    proc.terminate()


@pytest.fixture
async def pg_mem(hq, pglite_url, monkeypatch):
    monkeypatch.setenv("AHQ_DB_URL", pglite_url)
    reload_settings()
    db.reset_engine()
    from sqlalchemy import text
    from sqlmodel import SQLModel
    with db.engine().begin() as c:
        c.execute(text("DROP TABLE IF EXISTS memory CASCADE"))
        c.execute(text("DROP TABLE IF EXISTS alembic_version"))  # so init_db starts from empty
    SQLModel.metadata.drop_all(db.engine())
    db.init_db()
    assert memory.pgvector_enabled()
    hq.sign_in()
    yield hq


async def test_postgres_pgvector_search_and_lifecycle(pg_mem, embed_server):
    await use_embeddings(pg_mem, embed_server)
    await _search_and_lifecycle(pg_mem)
    assert (await pg_mem.http.get("/api/memory/stats")).json()["pgvector"] is True


async def test_postgres_keyword_only(pg_mem):
    await _search_and_lifecycle(pg_mem)


async def test_postgres_tidy(pg_mem, embed_server):
    await use_embeddings(pg_mem, embed_server)
    await _tidy_without_model(pg_mem)


async def test_searching_on_purpose_leaves_out_filler(hq, embed_server):
    """The recall tool is looser than automatic recall, but an unrelated query still finds nothing."""
    await use_embeddings(hq, embed_server, model=BIASED)
    for t in SEED:
        await remember(hq, t)
    loose = dict(strict=True, band=memory.SEARCH_BAND, min_margin=0.15 * memory.SEARCH_MARGIN_SHARE)
    assert await memory.search("List the open Zabbix problems.", **loose) == []
    [hit] = await memory.search("is pve1 running out of disk", **loose)
    assert hit.memory.text.startswith("pve1 root disk")


def test_overlap_goes_by_the_margin_when_there_is_one():
    from app import subagents
    assert subagents.overlaps({"score": 0.62, "margin": 0.20})
    assert not subagents.overlaps({"score": 0.65, "margin": 0.12})  # high raw score, but noise
    assert subagents.overlaps({"score": 0.61, "margin": None}) and not subagents.overlaps({"score": 0.5, "margin": None})


def test_word_fragments_and_plain_numbers_are_not_matches():
    t = memory.tokens
    # Contractions leave s and t behind; they matched a journal entry to a market question.
    assert not memory.strong_match(t("Here's what I couldn't verify in my notes"), t("I couldn't sleep; it's in my notes"))
    assert not memory.strong_match(t("the 2026 market"), t("in 2026 I set up TrueNAS"))
    assert memory.strong_match(t("check 10.0.0.5"), t("10.0.0.5 is the NAS"))
    # A long question needs a fifth of its telling words in common, not just two.
    long_q = t("synopsis stock market week investments impacted nvidia chips datacenter financing rates fed notes file")
    assert not memory.strong_match(long_q, t("notes file from my journal"))
    assert memory.strong_match(long_q, t("nvidia datacenter financing pause hit chip stocks"))


def test_automatic_recall_stays_short():
    from datetime import datetime, timezone
    from app import knowledge, memory
    from app.models import KnowledgeChunk, KnowledgeDoc, Memory
    now = datetime.now(timezone.utc)
    long_m = Memory(id="m1", text="Snake Eyes was asked: " + "verify this page " * 200, source="auto:delegation",
                    last_confirmed=now)
    short_m = Memory(id="m2", text="The NAS is called rewind.", source="chat", last_confirmed=now)
    block = memory.format_recall([memory.Hit(long_m, 0.9), memory.Hit(short_m, 0.8)])
    assert "[shortened: recall it for the rest]" in block and "The NAS is called rewind." in block
    assert len(block) < 1600

    def hit(i, n):
        return knowledge.Hit(KnowledgeChunk(text=f"excerpt{i} " + "word " * n, heading="", doc_id=f"d{i}",
                                            collection_id="c1"),
                             KnowledgeDoc(id=f"d{i}", title=f"Doc {i}", source_id="s1", collection_id="c1",
                                          path=f"d{i}.md"),
                             "Notes", 0.9, 0.9, 0.5, "the vault", True)
    block = knowledge.format_recall([hit(1, 200), hit(2, 200), hit(3, 200)])
    assert "excerpt1" in block and "excerpt2" in block and "excerpt3" not in block  # out of room
    body = block.split("for more, read_document for a whole document.", 1)[-1]
    assert sum(len(x) for x in body.split("\n") if x.startswith(("excerpt", "word"))) <= knowledge.RECALL_BUDGET + 10
