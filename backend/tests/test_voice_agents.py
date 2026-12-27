"""Voice choices per agent: a model of its own for voice mode (spoken.for_talking), and how voice
behaves in its chats."""

from __future__ import annotations

from pydantic_ai import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

from app import budgets, spoken
from app.llm import register_model_factory
from app.models import AgentDef, Role

from .conftest import _naming_the_chat, _planning


def test_the_agent_as_it_talks():
    a = AgentDef(name="Duke", provider_id="cloud", model="big", fallback_provider_id="x", fallback_model="other",
                 context_window=9000, sees_images=True, talk_provider_id="local", talk_model="big")
    fast = spoken.for_talking(a)
    assert fast is not a and fast.id == a.id and spoken.is_talking(fast) and not spoken.is_talking(a)
    assert (fast.provider_id, fast.model) == ("local", "big")  # the same name on another server is another model
    assert (fast.fallback_provider_id, fast.fallback_model) == ("cloud", "big")
    assert fast.context_window is None
    assert not fast.sees_images and (fast.vision_provider_id, fast.vision_model) == ("cloud", "big")
    assert a.model == "big" and a.provider_id == "cloud" and a.sees_images  # untouched
    assert not budgets.tool_applies(fast) and budgets.tool_applies(a)
    # A vision model it has stays.
    own = AgentDef(name="D", model="m", vision_provider_id="v", vision_model="eyes", sees_images=True, talk_model="t")
    assert spoken.for_talking(own).vision_model == "eyes"
    # Nothing chosen, or its own model: nothing changes.
    for b in (AgentDef(name="D", model="m"), AgentDef(name="D", provider_id="p", model="m", talk_provider_id="p", talk_model="m")):
        assert spoken.for_talking(b) is b and not spoken.is_talking(b)


async def test_voice_mode_answers_with_its_model(hq):
    asked: list[tuple[str, bool]] = []

    def model(name):
        def say(messages, info):
            if _naming_the_chat(messages) or _planning(messages):
                return ModelResponse(parts=[TextPart("ok")])
            tools = {t.name for t in info.function_tools}
            asked.append((name, "escalate" in tools))
            last = str(messages[-1].parts)
            if name == "fast" and "hard" in last:
                return ModelResponse(parts=[ToolCallPart("escalate", {"reason": "needs thought"})])
            if name == "fast" and "broken" in last:
                raise RuntimeError("out of order")
            return ModelResponse(parts=[TextPart(f"{name} says hi.")])
        return FunctionModel(say, model_name=name)

    register_model_factory("talk", model)
    a = await hq.agent(name="Duke", model="talk:main", talk_model="talk:fast", next_actions="off")
    t = await hq.thread(a["id"])
    await hq.start_worker()

    async def ask(text: str, n: int, **kw) -> str:
        r = await hq.http.post(f"/api/threads/{t['id']}/messages", json={"content": text, **kw})
        assert r.status_code == 202, r.text
        return (await hq.wait_agent_replies(t["id"], n))[-1]

    assert await ask("Hello", 1, voice=True) == "fast says hi."
    assert asked == [("fast", True)]
    assert await ask("Hello", 2) == "main says hi."  # typed
    assert asked[-1] == ("main", False)
    for n, text in ((3, "a hard one"), (4, "a broken one")):
        assert await ask(text, n, voice=True) == "main says hi."
        assert [x[0] for x in asked[-2:]] == ["fast", "main"]
    switched = [m.content for m in hq.messages(t["id"]) if m.role == Role.event and m.meta.get("kind") == "model_fallback"]
    assert len(switched) == 2 and all("switched to its main model talk:main" in x for x in switched)


async def test_choices_are_saved_and_travel(hq):
    r = await hq.http.post("/api/providers", json={"name": "Fast box", "kind": "openai_compatible", "base_url": "http://fast.test/v1"})
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    a = await hq.agent(name="Duke", model="fake:worker")
    assert (a["read_aloud"], a["read_brief"], a["send_speech"], a["talk_updates"], a["talk_model"]) == (False, False, False, True, "")
    body = {**a, "read_aloud": True, "talk_updates": False, "talk_provider_id": pid, "talk_model": ""}
    r = await hq.http.put(f"/api/agents/{a['id']}", json=body)
    assert r.status_code == 422 and "voice mode model" in r.text
    r = await hq.http.put(f"/api/agents/{a['id']}", json={**body, "talk_model": "quick"})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["read_aloud"] and not got["talk_updates"] and (got["talk_provider_id"], got["talk_model"]) == (pid, "quick")
    assert (await hq.http.delete(f"/api/providers/{pid}")).status_code == 409  # still used
    out = (await hq.http.get("/api/agents/export")).json()
    mine = next(x for x in out["agents"] if x["name"] == "Duke")
    assert mine["talk_provider"] == "Fast box" and "talk_provider_id" not in mine
    await hq.http.put(f"/api/agents/{a['id']}", json={**got, "talk_provider_id": None, "talk_model": "", "read_aloud": False})
    assert (await hq.http.post("/api/agents/import", json=out)).status_code == 200
    back = (await hq.http.get(f"/api/agents/{a['id']}")).json()
    assert back["talk_provider_id"] == pid and back["talk_model"] == "quick" and back["read_aloud"]
