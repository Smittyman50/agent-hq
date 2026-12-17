"""Release pages from the changelog (deploy/release/publish_release.py), against a fake Gitea
and GitHub and a real Git repository."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("publish_release", ROOT / "deploy/release/publish_release.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

CHANGELOG = """# Changelog

## Unreleased

Not out yet.

## 1.1.0 (2027-01-10)

See the [README](README.md#what-it-can-do), [Upgrading](./docs/deployment.md#upgrading),
[a site](https://example.com/README.md) and [above](#changelog).

### Fixes

- One

## 1.0.0 (2026-12-17)

The first release.
"""


class Forge:
    """Enough of the release API that Gitea and GitHub share."""

    def __init__(self) -> None:
        self.releases: dict[int, dict] = {}
        self.tags: dict[str, str] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.on_ref = None
        forge = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                forge.calls.append((self.command, self.path, self.headers["Authorization"]))
                out, last = None, self.path.rsplit("/", 1)[-1]
                if "/git/ref/tags/" in self.path:
                    if forge.on_ref:
                        forge.on_ref()
                    out = {"object": {"sha": forge.tags[last]}} if last in forge.tags else None
                elif "/releases/tags/" in self.path:
                    out = next((r for r in forge.releases.values() if r["tag_name"] == last), None)
                elif self.command in ("POST", "PATCH"):
                    rid = int(last) if self.command == "PATCH" else len(forge.releases) + 1
                    out = forge.releases[rid] = {"id": rid, "html_url": f"page/{rid}", **body}
                self.send_response(200 if out else 404)
                self.end_headers()
                self.wfile.write(json.dumps(out or {}).encode())

            do_GET = do_POST = do_PATCH = _do

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def forges():
    f = Forge(), Forge()
    yield f
    for x in f:
        x.server.shutdown()
        x.server.server_close()


@pytest.fixture
def repo(tmp_path, monkeypatch, forges):
    def git(*a):
        return subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@example.com", *a],
                              check=True, capture_output=True, text=True).stdout.strip()

    (tmp_path / "backend").mkdir()
    (tmp_path / "backend/pyproject.toml").write_text('[project]\nversion = "1.1.0"\n')
    (tmp_path / "CHANGELOG.md").write_text(CHANGELOG)
    git("init", "-q")
    git("add", "-A")
    git("commit", "-qm", "release")
    git("tag", "-a", "v1.1.0", "-m", "x")
    git("tag", "-a", "v1.2.0", "-m", "wrong")
    gitea, hub = forges
    hub.tags["v1.1.0"] = git("rev-parse", "refs/tags/v1.1.0")
    for k, v in {"RELEASE_TAG": "v1.1.0", "GITEA_URL": gitea.url, "GITEA_REPO": "me/agent-hq", "GITEA_TOKEN": "tea",
                 "GITHUB_REPO": "Me/agent-hq", "GITHUB_TOKEN": "hub", "GITHUB_REST_URL": hub.url}.items():
        monkeypatch.setenv(k, v)
    return tmp_path


def test_each_page_links_to_its_own_platform(repo, forges):
    gitea, hub = forges
    assert pr.main(["--repo-dir", str(repo)]) == 0
    [a], [b] = gitea.releases.values(), hub.releases.values()
    assert a["name"] == b["name"] == "Agent HQ 1.1.0" and not a["draft"] and not b["draft"]
    assert f"({gitea.url}/me/agent-hq/src/tag/v1.1.0/README.md#what-it-can-do)" in a["body"]
    assert f"({gitea.url}/me/agent-hq/src/tag/v1.1.0/docs/deployment.md#upgrading)" in a["body"]
    assert "github.com" not in a["body"]
    assert "(https://github.com/Me/agent-hq/blob/v1.1.0/README.md#what-it-can-do)" in b["body"]
    assert gitea.url not in b["body"]
    for body in (a["body"], b["body"]):  # only this version, other links as written
        assert "(https://example.com/README.md)" in body and "(#changelog)" in body
        assert body.endswith("- One") and "Not out yet" not in body and "first release" not in body
    # Each platform only ever sees its own token.
    assert {c[2] for c in gitea.calls} == {"token tea"} and {c[2] for c in hub.calls} == {"token hub"}


def test_running_it_again_updates_the_pages(repo, forges):
    for _ in range(2):
        assert pr.main(["--repo-dir", str(repo)]) == 0
    assert [len(f.releases) for f in forges] == [1, 1]


def test_without_github_only_gitea_is_published(repo, forges, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_REPO", "")
    assert pr.main(["--repo-dir", str(repo)]) == 0
    assert len(forges[0].releases) == 1 and not forges[1].calls
    assert "skipped" in capsys.readouterr().out


def test_github_waits_for_the_mirrored_tag(repo, forges):
    hub = forges[1]
    sha, asked = hub.tags.pop("v1.1.0"), []

    def arrive():
        asked.append(1)
        if len(asked) == 3:
            hub.tags["v1.1.0"] = sha

    hub.on_ref = arrive
    pr.wait_for_tag(f"{hub.url}/repos/Me/agent-hq", "hub", "v1.1.0", sha, 10, every=0.01)
    assert len(asked) == 3


@pytest.mark.parametrize("there", [None, "0" * 40])
def test_github_gets_no_page_without_the_same_tag(repo, forges, capsys, there):
    hub = forges[1]
    hub.tags = {"v1.1.0": there} if there else {}
    assert pr.main(["--repo-dir", str(repo), "--wait", "0"]) == 1
    assert not hub.releases and "RELEASE FAILED" in capsys.readouterr().err


@pytest.mark.parametrize("tag, why", [("v1.2.0", "pyproject.toml"), ("vnext", "isn't a release tag")])
def test_a_tag_that_does_not_match_publishes_nothing(repo, forges, monkeypatch, capsys, tag, why):
    monkeypatch.setenv("RELEASE_TAG", tag)
    assert pr.main(["--repo-dir", str(repo)]) == 1
    assert why in capsys.readouterr().err
    assert not forges[0].calls and not forges[1].calls


def test_a_version_without_notes_is_refused():
    with pytest.raises(pr.ReleaseError, match="no notes"):
        pr.notes_for("## 1.1.0\n\n## 1.0.0\n\nText\n", "1.1.0")
    with pytest.raises(pr.ReleaseError, match="no notes"):
        pr.notes_for("## 1.1.01\n\nText\n", "1.1.0")


def test_the_real_changelog_has_notes_for_the_current_version():
    from app.version import read_number

    assert pr.notes_for((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), read_number(ROOT / "backend"))
