"""What a worker prepares when it starts (app/warm.py)."""

from __future__ import annotations

from app import llm, skills, warm


async def test_models_are_set_up_and_nothing_is_asked(hq, monkeypatch):
    ids = {}
    for name in ("box", "off"):
        r = await hq.http.post("/api/providers", json={"name": name, "kind": "openai_compatible", "base_url": f"http://{name}.test/v1",
                                                       "enabled": name == "box"})
        assert r.status_code == 201, r.text
        ids[name] = r.json()["id"]
    await hq.agent(name="Duke", provider_id=ids["box"], model="big", talk_provider_id=ids["box"], talk_model="quick")
    await hq.agent(name="Scarlett", provider_id=ids["box"], model="quick", fallback_provider_id=ids["off"], fallback_model="gone")
    built: list[str] = []
    real = llm.build_provider_model
    monkeypatch.setattr(llm, "build_provider_model", lambda p, model: built.append(model) or real(p, model))
    order: list[str] = []

    async def matching():
        order.append("skills")
    monkeypatch.setattr(skills, "warm", matching)
    await warm.warm()
    assert sorted(built) == ["big", "quick"]  # each once; the provider that's off stops nothing
    assert order == ["skills"]


async def test_trouble_with_the_models_leaves_the_rest(hq, monkeypatch):
    def broken():
        raise OSError("no database yet")
    done: list[int] = []

    async def matching():
        done.append(1)
    monkeypatch.setattr(warm, "_models", broken)
    monkeypatch.setattr(skills, "warm", matching)
    await warm.warm()
    assert done == [1]
