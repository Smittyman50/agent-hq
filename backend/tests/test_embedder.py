"""The local embedder: deployed from Settings -> Memory as a container Agent HQ manages, kept
running and checked, and used for memory and the knowledge library once it works.

Docker is the fake engine from test_resources (plus pulls, logs and /version). The embedder
itself is a fake text-embeddings-inference server on a free port, answering over real HTTP,
so hq's check and memory's own embedding calls both go through the network."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import socket
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app import db, embedder, resources
from app.config import reload_settings
from app.models import ModelProvider

from .test_resources import FakeDocker

DIMS = 64
X86 = "ghcr.io/huggingface/text-embeddings-inference:cpu-1.9"
ARM = "ghcr.io/huggingface/text-embeddings-inference:cpu-arm64-1.9"


# --------------------------------------------------------------------------- fakes


class FakeTEI:
    """text-embeddings-inference: /health and the OpenAI-style /v1/embeddings.

    mode: ok | loading (health 503, as while the model downloads) | nonsense (every text gets
    the same vector) | nan | broken (embeddings answer 500)."""

    def __init__(self) -> None:
        self.mode = "ok"
        self.inputs: list[str] = []
        self.models: list[str] = []
        self.app = FastAPI()
        self.app.get("/health")(self._health)
        self.app.post("/v1/embeddings")(self._embed)
        self.port = 0
        self.server: uvicorn.Server | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @staticmethod
    def vector(text: str) -> list[float]:
        """Words hashed into DIMS buckets: texts sharing words point the same way."""
        v = [0.0] * DIMS
        for w in re.findall(r"[a-z0-9]+", text.lower().split(":", 1)[-1]):
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIMS] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]

    async def _health(self):
        return JSONResponse({}, status_code=503 if self.mode == "loading" else 200)

    async def _embed(self, request: Request):
        body = await request.json()
        texts = body["input"] if isinstance(body["input"], list) else [body["input"]]
        self.inputs += texts
        self.models.append(body.get("model"))
        if self.mode == "broken":
            return JSONResponse({"error": "model crashed"}, status_code=500)
        if self.mode == "nonsense":
            vecs = [[1.0] + [0.0] * (DIMS - 1) for _ in texts]
        elif self.mode == "nan":
            vecs = [[float("nan")] * DIMS for _ in texts]
        else:
            vecs = [self.vector(t) for t in texts]
        data = {"object": "list", "data": [{"object": "embedding", "index": i, "embedding": v}
                                           for i, v in enumerate(vecs)]}
        return _raw_json(data)  # json.dumps writes NaN as NaN, the way a broken server might

    def start(self) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port,
                                                    log_level="warning", lifespan="off"))
        threading.Thread(target=self.server.run, daemon=True).start()
        for _ in range(200):
            if self.server.started:
                return
            time.sleep(0.02)
        raise RuntimeError("fake TEI didn't start")

    def stop(self) -> None:
        if self.server:
            self.server.should_exit = True


def _raw_json(obj) -> Response:
    return Response(json.dumps(obj, allow_nan=True), media_type="application/json")


# What text-embeddings-inference logs (colours and all) while it downloads the model.
TEI_STARTING = ("\x1b[2m2026-12-02T16:30:00.120Z\x1b[0m \x1b[32m INFO\x1b[0m text_embeddings_router: "
                "router/src/main.rs:185: Args { model_id: \"nomic-ai/nomic-embed-text-v1.5\" }\n"
                "\x1b[2m2026-12-02T16:30:01.004Z\x1b[0m \x1b[32m INFO\x1b[0m download_artifacts: "
                "text_embeddings_core::download: core/src/download.rs:20: Starting download\n")


class EmbedDocker(FakeDocker):
    """The fake engine, plus what the embedder needs: /version, pulls and logs."""

    def __init__(self, arch: str = "amd64") -> None:
        super().__init__(images=())
        self.arch = arch
        self.pulls: list[str] = []
        self.pull_error: str | None = None
        self.log_text = TEI_STARTING

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/version":
            self.calls.append((req.method, path))
            return httpx.Response(200, json={"Arch": self.arch, "Os": "linux"})
        if path == "/images/create":
            self.calls.append((req.method, path))
            image = f"{req.url.params['fromImage']}:{req.url.params['tag']}"
            self.pulls.append(image)
            lines = [{"status": "Pulling from huggingface/text-embeddings-inference"}]
            if self.pull_error:
                lines.append({"error": self.pull_error})
            else:
                lines.append({"status": f"Downloaded newer image for {image}"})
                self.images.add(image)
                self.ids[image] = f"sha256:{image}#1"
            return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())
        if path.endswith("/logs"):
            self.calls.append((req.method, path))
            out = b""
            for line in self.log_text.encode().splitlines(keepends=True):
                out += bytes([2, 0, 0, 0]) + len(line).to_bytes(4, "big") + line  # stderr frames
            return httpx.Response(200, content=out)
        return super().handler(req)


@pytest.fixture
def tei(monkeypatch):
    fake = FakeTEI()
    fake.start()
    monkeypatch.setenv("AHQ_EMBEDDER_URL", fake.url)
    reload_settings()
    yield fake
    fake.stop()


@pytest.fixture
def docker(monkeypatch):
    fake = EmbedDocker()
    monkeypatch.setattr(resources, "docker",
                        lambda: resources.Docker(url="http://docker", transport=httpx.MockTransport(fake.handler)))
    return fake


async def settle() -> None:
    """Wait for the embedder's background work (the deploy, then re-embedding)."""
    for _ in range(50):
        pending = [t for t in embedder._tasks if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)
    raise AssertionError("background work never finished")


async def deploy(hq, **body) -> dict:
    r = await hq.http.post("/api/embedder", json=body)
    assert r.status_code == 202, r.text
    await settle()
    return r.json()


async def ready(hq) -> dict:
    """Deploy with the defaults and look until it passes its check."""
    await deploy(hq)
    for _ in range(3):
        await embedder.ensure()
        if embedder.get_state()["status"] == "ready":
            await settle()
            return (await hq.http.get("/api/embedder")).json()
    raise AssertionError(f"not ready: {embedder.get_state()}")


def container(docker) -> dict:
    return docker.containers[embedder.CONTAINER]


# --------------------------------------------------------------------------- deploying


async def test_deploy_from_the_ui_pulls_runs_and_switches_memory_to_it(hq, docker, tei):
    # A memory from before: keyword-only until there's an embedding model.
    r = await hq.http.post("/api/memory", json={"text": "pve1 keeps its ISO images on the tank pool"})
    assert r.status_code == 201
    assert (await hq.http.get("/api/embedder")).json()["status"] == "off"

    view = await deploy(hq)
    assert view["enabled"] and view["status"] in ("starting", "pulling", "ready")
    assert docker.pulls == [X86]  # pulled once, for this host's CPU

    c = container(docker)["body"]
    assert c["Image"] == X86
    assert "MODEL_ID=nomic-ai/nomic-embed-text-v1.5" in c["Env"] and "AUTO_TRUNCATE=true" in c["Env"]
    assert c["NetworkingConfig"]["EndpointsConfig"]["agent-hq_default"]["Aliases"] == ["embedder"]
    assert c["HostConfig"]["Mounts"][0] == {"Type": "volume", "Source": "ahq-embedder-models", "Target": "/data",
                                            "VolumeOptions": {"Labels": {"agent-hq.service": "embedder"}}}
    assert c["HostConfig"]["NanoCpus"] == 4_000_000_000 and c["HostConfig"]["Memory"] == 2 * 1024 ** 3
    assert c["HostConfig"]["RestartPolicy"] == {"Name": "unless-stopped"}
    assert container(docker)["State"]["Status"] == "running"

    view = await ready(hq)
    assert view["status"] == "ready" and view["dims"] == DIMS and view["latency_ms"] >= 0
    assert view["in_use"] and view["error"] is None and view["ok_at"]

    # It's a provider like any other, pointing at the embedder...
    with db.session() as s:
        p = s.get(ModelProvider, view["provider_id"])
        assert (p.name, p.kind.value, p.base_url, p.enabled) == ("Local embedder", "openai_compatible",
                                                                 f"{tei.url}/v1", True)
    # ...that memory now uses, and the old memory was re-embedded through it.
    cfg = (await hq.http.get("/api/memory/settings")).json()
    assert (cfg["embedding_provider_id"], cfg["embedding_model"]) == (p.id, "nomic-ai/nomic-embed-text-v1.5")
    stats = (await hq.http.get("/api/memory/stats")).json()
    assert stats["embedded_with_current_model"] == 1
    assert "search_document: pve1 keeps its ISO images on the tank pool" in tei.inputs
    found = (await hq.http.get("/api/memory", params={"query": "where are the ISO images on pve1"})).json()
    assert found and "tank pool" in found[0]["text"]
    assert any(t.startswith("search_query: where are the ISO images") for t in tei.inputs)

    # Use-for-memory happens once: switching memory back by hand isn't undone by the next check.
    await hq.http.put("/api/memory/settings", json={"embedding_provider_id": None, "embedding_model": ""})
    await embedder.ensure()
    assert not (await hq.http.get("/api/embedder")).json()["in_use"]
    r = await hq.http.post("/api/embedder/use-for-memory")
    assert r.status_code == 200 and r.json()["in_use"]
    await settle()


async def test_deploy_without_switching_memory(hq, docker, tei):
    await deploy(hq, use_for_memory=False)
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "ready" and not view["in_use"]
    assert (await hq.http.get("/api/memory/settings")).json()["embedding_model"] == ""


async def test_arm_host_gets_the_arm_image(hq, docker, tei):
    docker.arch = "arm64"
    await deploy(hq)
    assert docker.pulls == [ARM] and container(docker)["body"]["Image"] == ARM


async def test_image_already_there_is_not_pulled_again(hq, docker, tei):
    docker.images.add(X86)
    docker.ids[X86] = f"sha256:{X86}#1"
    await deploy(hq)
    assert docker.pulls == [] and embedder.CONTAINER in docker.containers


async def test_a_failed_pull_is_shown(hq, docker, tei):
    docker.pull_error = "manifest unknown"
    await deploy(hq)
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "error" and "manifest unknown" in view["error"]
    assert embedder.CONTAINER not in docker.containers
    docker.pull_error = None  # fixed: the next check deploys it
    await embedder.ensure()
    assert embedder.CONTAINER in docker.containers


async def test_bad_settings_and_no_docker_are_refused(hq, tei):
    r = await hq.http.post("/api/embedder", json={"model": "nomic-embed-text"})
    assert r.status_code == 409 and "Docker" in r.json()["detail"]  # no docker fixture: no Docker access
    assert (await hq.http.get("/api/embedder")).json()["docker"] is False


async def test_bad_settings_are_refused(hq, docker, tei):
    for body, word in (({"model": "nomic-embed-text"}, "Hugging Face"), ({"cpus": 0}, "CPUs"),
                       ({"memory_gb": 500}, "memory")):
        r = await hq.http.post("/api/embedder", json=body)
        assert r.status_code == 422 and word in r.json()["detail"], r.text
    assert embedder.CONTAINER not in docker.containers


# --------------------------------------------------------------------------- looking after it


async def test_it_reports_starting_while_the_model_loads(hq, docker, tei):
    tei.mode = "loading"
    await deploy(hq)
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "starting"
    assert view["message"] == ("Starting: Starting download. "
                               "It answers once the model is downloaded and loaded."), view["message"]
    assert "\x1b" not in view["log_tail"] and "Starting download" in view["log_tail"]
    assert not view["in_use"]  # memory isn't switched to something that doesn't work yet
    tei.mode = "ok"
    await embedder.ensure()
    await settle()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "ready" and view["in_use"]


async def test_one_that_never_starts_shows_its_log(hq, docker, tei):
    tei.mode = "broken"
    docker.log_text = "Starting model backend\nError: could not load the model\n"
    await deploy(hq)
    embedder.set_state(started_at=time.time() - embedder.STARTUP_GRACE - 1)
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "error" and "hasn't worked since it started" in view["error"]
    assert "could not load the model" in view["log_tail"]


@pytest.mark.parametrize("mode, why", [("nonsense", "don't make sense"), ("nan", "NaN"),
                                       ("broken", "embedding failed (500)")])
async def test_a_failing_embedder_is_restarted_after_three_checks(hq, docker, tei, mode, why):
    await ready(hq)
    tei.mode = mode
    for n in (1, 2):
        await embedder.ensure()
        view = (await hq.http.get("/api/embedder")).json()
        assert view["status"] == "unhealthy" and view["failures"] == n and why in view["error"]
    assert ("POST", f"/containers/{embedder.CONTAINER}/restart") not in docker.calls
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "starting" and "Restarted after 3 failed checks" in view["message"]
    assert ("POST", f"/containers/{embedder.CONTAINER}/restart") in docker.calls
    tei.mode = "ok"
    await embedder.ensure()
    assert embedder.get_state()["status"] == "ready"


async def test_unreachable_embedder_fails_its_check(hq, docker, tei):
    await ready(hq)
    tei.stop()
    await asyncio.sleep(0.3)
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "unhealthy" and "can't reach" in view["error"]


async def test_a_missing_or_stopped_container_comes_back(hq, docker, tei):
    await ready(hq)
    del docker.containers[embedder.CONTAINER]  # someone removed it
    await embedder.ensure()
    assert container(docker)["State"]["Status"] == "running"
    await embedder.ensure()
    assert embedder.get_state()["status"] == "ready"

    container(docker)["State"]["Status"] = "exited"  # stopped (e.g. docker stop)
    await embedder.ensure()
    assert container(docker)["State"]["Status"] == "running"
    assert embedder.get_state()["status"] == "starting"
    await embedder.ensure()
    assert embedder.get_state()["status"] == "ready"


async def test_new_settings_recreate_it_and_keep_the_model(hq, docker, tei):
    await ready(hq)
    await deploy(hq, cpus=2, memory_gb=3, model="BAAI/bge-small-en-v1.5")
    c = container(docker)["body"]
    assert c["HostConfig"]["NanoCpus"] == 2_000_000_000 and c["HostConfig"]["Memory"] == 3 * 1024 ** 3
    assert "MODEL_ID=BAAI/bge-small-en-v1.5" in c["Env"]
    assert c["HostConfig"]["Mounts"][0]["Source"] == "ahq-embedder-models"
    await embedder.ensure()
    await settle()
    assert (await hq.http.get("/api/memory/settings")).json()["embedding_model"] == "BAAI/bge-small-en-v1.5"
    assert tei.models[-1] == "BAAI/bge-small-en-v1.5"


async def test_check_now_and_restart_from_the_ui(hq, docker, tei):
    assert (await hq.http.post("/api/embedder/check")).status_code == 409  # not deployed
    await ready(hq)
    r = await hq.http.post("/api/embedder/check")
    assert r.status_code == 200 and r.json()["status"] == "ready"
    r = await hq.http.post("/api/embedder/restart")
    assert r.status_code == 200 and r.json()["status"] == "starting"
    assert ("POST", f"/containers/{embedder.CONTAINER}/restart") in docker.calls


async def test_the_system_status_shows_it(hq, docker, tei):
    assert (await hq.http.get("/api/system/status")).json()["embedder"] is None
    await ready(hq)
    assert (await hq.http.get("/api/system/status")).json()["embedder"] == "ready"


# --------------------------------------------------------------------------- removing it


async def test_remove_keeps_the_model_unless_asked_and_memory_falls_back(hq, docker, tei):
    view = await ready(hq)
    await hq.http.post("/api/memory", json={"text": "OPNsense updates go out on Sunday nights"})
    r = await hq.http.delete("/api/embedder")
    assert r.status_code == 200 and r.json()["status"] == "off" and not r.json()["enabled"]
    assert embedder.CONTAINER not in docker.containers
    assert "ahq-embedder-models" in docker.volumes  # the download is kept for next time
    with db.session() as s:
        assert s.get(ModelProvider, view["provider_id"]).enabled is False
    # Memory doesn't wait on a server that's gone: keyword search straight away.
    tei.stop()
    found = (await hq.http.get("/api/memory", params={"query": "OPNsense updates"})).json()
    assert found and "Sunday" in found[0]["text"]

    await embedder.ensure()  # off stays off
    assert embedder.CONTAINER not in docker.containers

    await hq.http.delete("/api/embedder", params={"remove_model": True})
    assert "ahq-embedder-models" not in docker.volumes


async def test_a_container_left_behind_after_remove_is_cleaned_up(hq, docker, tei):
    await ready(hq)
    embedder.save_config(enabled=False)  # as if removed while a deploy was still creating it
    await embedder.ensure()
    assert embedder.CONTAINER not in docker.containers


# --------------------------------------------------------------------------- the deploy check


async def test_command_line_check(hq, docker, tei, capsys):
    assert await embedder._cli_check(0) == 0
    assert "not enabled" in capsys.readouterr().out
    await ready(hq)
    assert await embedder._cli_check(0) == 0
    assert "OK (nomic-ai/nomic-embed-text-v1.5, 64 dimensions" in capsys.readouterr().out
    tei.mode = "nonsense"
    assert await embedder._cli_check(0) == 1
    assert "FAILED" in capsys.readouterr().out


async def test_docker_log_frames_are_decoded(docker):
    d = resources.Docker(url="http://docker", transport=httpx.MockTransport(docker.handler))
    docker.containers["x"] = {}
    docker.log_text = "Starting model backend\nError: could not load the model\n"
    assert await d.logs("x") == "Starting model backend\nError: could not load the model"


async def test_switching_to_it_re_embeds_the_knowledge_library(hq, docker, tei):
    from app.models import KnowledgeChunk
    from sqlmodel import select

    from .test_knowledge import _collection, _wait_ready

    col = await _collection(hq)
    src = (await hq.http.post(f"/api/knowledge/collections/{col['id']}/sources", json={"kind": "upload"})).json()
    await hq.http.post(f"/api/knowledge/sources/{src['id']}/files", files=[(
        "files", ("ups.md", b"# UPS\nThe UPS in the rack is an APC SMT1500; runtime is 25 minutes.", "text/markdown"))])
    await _wait_ready(hq, src["id"])
    with db.session() as s:
        assert {c.embedding_model for c in s.exec(select(KnowledgeChunk)).all()} == {None}  # keywords only

    await ready(hq)
    with db.session() as s:
        assert {c.embedding_model for c in s.exec(select(KnowledgeChunk)).all()} == {"nomic-ai/nomic-embed-text-v1.5"}
    assert any("APC SMT1500" in t for t in tei.inputs)
    res = (await hq.http.get("/api/knowledge/search", params={"q": "how long does the UPS last"})).json()
    assert res and "SMT1500" in json.dumps(res)


async def test_the_model_picker_lists_its_one_model(hq, docker, tei):
    view = await ready(hq)  # the fake, like TEI, has no model list: Agent HQ answers for it
    r = await hq.http.get(f"/api/providers/{view['provider_id']}/models")
    assert r.status_code == 200 and r.json() == [{"id": "nomic-ai/nomic-embed-text-v1.5", "details": "local embedder"}]


@pytest.mark.parametrize("log_line, says", [
    ("2026-12-02T16:30:02Z ERROR download_artifacts: core/src/download.rs:40: Could not download model "
     "artifacts: request error: error sending request for url (https://huggingface.co/api/models/x): "
     "dns error: failed to lookup address information", "can't download the model from huggingface.co"),
    ("Error: Could not download model artifacts\nCaused by: 404 Not Found", "doesn't have that model"),
])
async def test_a_download_that_cant_work_is_an_error_at_once(hq, docker, tei, log_line, says):
    """No waiting out the 15 minutes when the log already says it can't download the model."""
    tei.mode = "loading"
    docker.log_text = TEI_STARTING + log_line + "\n"
    await deploy(hq)
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "error" and says in view["error"], view["error"]
    assert "agent-hq_default" in view["error"] or "model ID" in view["error"]
    assert log_line.splitlines()[0][:40] in view["log_tail"]


async def test_one_that_restarted_but_is_running_again_is_still_starting(hq, docker, tei):
    """Restarts alone aren't a verdict: it's running and warming up, so it may still come up."""
    tei.mode = "loading"
    docker.log_text = ('{"timestamp":"2026-12-02T20:22:34.907857Z","level":"INFO","message":"Warming up model",'
                       '"target":"text_embeddings_router","filename":"router/src/lib.rs","line_number":301}\n')
    await deploy(hq)
    c = container(docker)
    c["State"] = {"Status": "running", "ExitCode": 0}
    c["RestartCount"] = 2
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "starting" and view["error"] is None
    assert view["message"].startswith("Starting: Warming up model.")
    assert "has restarted 2 times so far" in view["message"]
    assert view["log_tail"].endswith("INFO text_embeddings_router: Warming up model")


async def test_one_that_keeps_exiting_is_an_error_at_once(hq, docker, tei):
    tei.mode = "loading"
    await deploy(hq)
    c = container(docker)
    c["State"] = {"Status": "restarting", "ExitCode": 137}
    c["RestartCount"] = 3
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "error" and "keeps stopping (exit code 137, restarted 3 times)" in view["error"]


async def test_ready_but_out_of_reach_says_which_network(hq, docker, tei):
    await deploy(hq)
    docker.log_text = TEI_STARTING + "2026-12-02T16:31:00Z  INFO text_embeddings_router: router/src/lib.rs:1: Ready\n"
    tei.stop()  # running and ready, but hq can't reach it (not on its network)
    await asyncio.sleep(0.3)
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "error" and "says it's ready, but Agent HQ can't reach it" in view["error"]
    assert "agent-hq_default" in view["error"]


async def test_a_proxy_for_the_download(hq, docker, tei, monkeypatch):
    monkeypatch.setenv("AHQ_EMBEDDER_PROXY", "http://squid.home.arpa:3128")
    reload_settings()
    await deploy(hq)
    env = container(docker)["body"]["Env"]
    assert "HTTPS_PROXY=http://squid.home.arpa:3128" in env and "NO_PROXY=localhost,127.0.0.1" in env


async def test_json_logs_read_like_plain_ones(hq, docker, tei):
    """TEI can log JSON: the page shows the message, not the raw JSON."""
    tei.mode = "loading"
    docker.log_text = ('{"timestamp":"2026-12-02T20:21:13.227368Z","level":"INFO","fields":{"message":'
                       '"Downloading `onnx/model.onnx`"},"target":"text_embeddings_backend","filename":'
                       '"backends/src/lib.rs","line_number":412}\n')
    await deploy(hq)
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["message"].startswith("Starting: Downloading `onnx/model.onnx`. It answers once"), view["message"]
    assert view["log_tail"] == "2026-12-02T20:21:13.227368Z INFO text_embeddings_backend: Downloading `onnx/model.onnx`"


def _json_log(message: str, level: str = "INFO") -> str:
    return json.dumps({"timestamp": "2026-12-02T21:11:13.048313Z", "level": level, "message": message,
                       "target": "text_embeddings_router", "filename": "router/src/lib.rs", "line_number": 302})


# What the deploy log showed: it reaches the warm-up, then starts over with no error line.
WARM_UP_DEATH = "\n".join([
    _json_log("Args { model_id: \"nom**-**/*****-*****-****-v1.5\", max_batch_tokens: 16384, auto_truncate: true }"),
    _json_log("Starting download"),
    _json_log("Could not start ORT backend: Could not start backend: Failed to parse `config.json`: "
              "duplicate field `hidden_size` at line 38 column 10", "ERROR"),
    _json_log("Starting NomicBert model on Cpu"),
    _json_log("Warming up model"),
    _json_log("Args { model_id: \"nom**-**/*****-*****-****-v1.5\", max_batch_tokens: 16384, auto_truncate: true }"),
    _json_log("Starting download"),
    _json_log("Starting NomicBert model on Cpu"),
    _json_log("Warming up model"),
]) + "\n"


async def test_dying_while_warming_up_is_reported_as_out_of_memory(hq, docker, tei):
    tei.mode = "loading"
    docker.log_text = WARM_UP_DEATH
    await deploy(hq)
    c = container(docker)
    c["State"] = {"Status": "running", "ExitCode": 0}
    c["HostConfig"] = c["body"]["HostConfig"]
    c["RestartCount"] = 1
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "starting"  # once could be anything
    assert view["message"].startswith("Starting: Warming up model.")
    c["RestartCount"] = 2
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "error", view
    assert "runs out of memory while loading the model (its limit is 2 GB)" in view["error"]


async def test_out_of_memory_flag_is_reported(hq, docker, tei):
    tei.mode = "loading"
    await deploy(hq)
    c = container(docker)
    c["State"] = {"Status": "restarting", "ExitCode": 137, "OOMKilled": True}
    await embedder.ensure()
    view = (await hq.http.get("/api/embedder")).json()
    assert view["status"] == "error" and "runs out of memory" in view["error"]


async def test_warm_up_is_kept_small_and_old_containers_are_recreated(hq, docker, tei):
    await deploy(hq)
    env = container(docker)["body"]["Env"]
    assert "MAX_BATCH_TOKENS=2048" in env and "AUTO_TRUNCATE=true" in env
    # An embedder made before this setting (a different spec) is recreated on the next look.
    container(docker)["Labels"]["agent-hq.spec"] = "made-by-an-older-version"
    first = docker.calls.count(("POST", "/containers/create"))
    await embedder.ensure()
    assert docker.calls.count(("POST", "/containers/create")) == first + 1


def test_log_messages_are_read_from_plain_and_json_lines():
    plain = "2026-12-02T16:30:01.004Z  INFO download_artifacts: core/src/download.rs:20: Starting download"
    assert embedder._message(plain) == "Starting download"
    line = embedder._readable(_json_log("Args { model_id: \"x\", port: 80 }"))
    assert embedder._message(line) == "Args { model_id: \"x\", port: 80 }"


async def test_threads_match_the_cpu_limit(hq, docker, tei):
    """OpenMP and MKL count the host's cores, not the container's quota: told the quota instead,
    they don't run more threads than they get CPU time for."""
    await deploy(hq, cpus=4)
    env = container(docker)["body"]["Env"]
    for var in ("OMP_NUM_THREADS=4", "MKL_NUM_THREADS=4", "RAYON_NUM_THREADS=4", "TOKENIZATION_WORKERS=2"):
        assert var in env, var
    await deploy(hq, cpus=0.5)  # at least one thread, and a new setting recreates the container
    env = container(docker)["body"]["Env"]
    assert "OMP_NUM_THREADS=1" in env and "TOKENIZATION_WORKERS=1" in env
    assert container(docker)["body"]["HostConfig"]["NanoCpus"] == 500_000_000


async def test_the_embedding_is_timed_apart_from_the_whole_check(hq, docker, tei):
    view = await ready(hq)
    assert 0 <= view["latency_ms"] <= view["check_ms"]
