"""The version shown in the API and on Settings -> System (app/version.py)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from app import version
from app.main import create_app

BACKEND = Path(__file__).resolve().parent.parent


def _root(tmp_path: Path, build_info: str | None) -> Path:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "agent-hq"\nversion = "1.2.0"\n')
    if build_info is not None:
        (tmp_path / "build-info").write_text(build_info)
    return tmp_path


@pytest.mark.parametrize("build_info, shown", [
    ("ee1f6e6\nv1.2.0\n", "1.2.0"),             # the release itself
    ("ee1f6e6\nnightly v1.2.0\n", "1.2.0"),     # with another tag on the same commit
    ("ee1f6e6\n\n", "1.2.0+ee1f6e6"),           # a commit after it
    ("ee1f6e6\nv1.1.0\n", "1.2.0+ee1f6e6"),     # tagged as something else
    ("\n\n", "1.2.0"),                          # built without Git history
    ("", "1.2.0"),
    (None, "1.2.0"),                            # running from source
])
def test_a_release_shows_its_number_and_any_other_build_its_commit(tmp_path, build_info, shown):
    assert version.describe(_root(tmp_path, build_info)) == shown


def test_the_lock_and_the_changelog_agree_with_pyproject():
    """What a release commit has to change together (docs/development.md, Releases)."""
    number = version.read_number(BACKEND)
    assert re.fullmatch(r"\d+\.\d+\.\d+", number)
    lock = tomllib.loads((BACKEND / "uv.lock").read_text(encoding="utf-8"))
    assert [p["version"] for p in lock["package"] if p["name"] == "agent-hq"] == [number]
    changelog = (BACKEND.parent / "CHANGELOG.md").read_text(encoding="utf-8")
    releases = re.findall(r"^## \[?(\d+\.\d+\.\d+)", changelog, re.M)
    assert releases[0] == number


def test_the_api_carries_the_version():
    assert create_app().version == version.VERSION


async def test_system_status_shows_the_version(hq):
    status = (await hq.http.get("/api/system/status")).json()
    assert status["version"] == version.VERSION
