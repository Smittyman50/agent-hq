#!/usr/bin/env python3
"""Publish a release page on Gitea and GitHub from CHANGELOG.md.

Run by .gitea/workflows/release.yaml when a version tag is pushed. It reads the changelog and
the version as they are at the tag, and creates the release on each platform, or updates the
one that's there, so it's safe to run again. Links to files in the changelog, such as
README.md, point at that file at that tag on the platform the page is on.

Before publishing anything it checks that the tag, backend/pyproject.toml and the changelog
name the same version.

Environment: RELEASE_TAG, GITEA_URL, GITEA_REPO, GITEA_TOKEN, and for GitHub GITHUB_REPO and
GITHUB_TOKEN (GITHUB_REPO empty = no GitHub page). Only Python's standard library is needed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

TAG = re.compile(r"v(\d+\.\d+\.\d+)")


class ReleaseError(Exception):
    """Something to fix before this release can be published."""


def git(repo_dir: str, *args: str) -> str:
    p = subprocess.run(["git", "-C", repo_dir, *args], capture_output=True, encoding="utf-8")
    if p.returncode:
        raise ReleaseError(f"git {' '.join(args)}: {p.stderr.strip()}")
    return p.stdout


def version_of(tag: str) -> str:
    m = TAG.fullmatch(tag)
    if not m:
        raise ReleaseError(f"{tag!r} isn't a release tag (expected something like v1.2.0)")
    return m[1]


def check_version(pyproject: str, version: str) -> None:
    m = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.M)
    if not m or m[1] != version:
        raise ReleaseError(f"the tag says {version}, but backend/pyproject.toml at that tag says "
                           f"{m[1] if m else 'nothing'}")


def notes_for(changelog: str, version: str) -> str:
    """The changelog's section for a version, without its heading."""
    m = re.search(rf"^## \[?{re.escape(version)}\]?(?:[ \t][^\n]*)?\n(.*?)(?=^## |\Z)",
                  changelog.replace("\r\n", "\n"), re.M | re.S)
    if not m or not m[1].strip():
        raise ReleaseError(f"CHANGELOG.md at that tag has no notes for {version}")
    return m[1].strip()


def link_files(notes: str, base: str) -> str:
    """Links to files in the repository become links to them under base. Full addresses
    (https:, mailto:), links within the page (#...) and absolute paths are left alone."""
    return re.sub(r"\]\((?![a-zA-Z][a-zA-Z0-9+.-]*:|[#/])(?:\./)?([^)\s]+)",
                  lambda m: f"]({base}/{m[1]}", notes)


def call(method: str, url: str, token: str, body: dict | None = None):
    """The decoded answer, or None for a 404."""
    req = urllib.request.Request(url, method=method,
                                 data=None if body is None else json.dumps(body).encode())
    req.add_header("Authorization", f"token {token}")
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "agent-hq-release")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404 and method == "GET":
            return None
        detail = e.read().decode(errors="replace")[:500]
        raise ReleaseError(f"{method} {url} answered {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise ReleaseError(f"couldn't reach {url}: {e.reason}") from None


def publish(api: str, token: str, tag: str, title: str, notes: str, extra: dict | None = None) -> str:
    """Create the tag's release, or update it. Returns its address."""
    body = {"tag_name": tag, "name": title, "body": notes, "draft": False, "prerelease": False,
            **(extra or {})}
    existing = call("GET", f"{api}/releases/tags/{urllib.parse.quote(tag, safe='')}", token)
    if existing:
        done = call("PATCH", f"{api}/releases/{existing['id']}", token, body)
    else:
        done = call("POST", f"{api}/releases", token, body)
    return done["html_url"]


def wait_for_tag(api: str, token: str, tag: str, sha: str, seconds: float, every: float = 10) -> None:
    """Wait for the mirror to bring the tag to GitHub. Without this, GitHub would make a tag
    of its own, on whatever its main branch is at."""
    deadline = time.monotonic() + seconds
    while True:
        ref = call("GET", f"{api}/git/ref/tags/{urllib.parse.quote(tag, safe='')}", token)
        if ref:
            if ref["object"]["sha"] != sha:
                raise ReleaseError(f"{tag} on GitHub isn't the same tag as on Gitea")
            return
        if time.monotonic() >= deadline:
            raise ReleaseError(f"{tag} hasn't reached GitHub (or the token can't read the "
                               "repository). Once it's there, run the Release workflow again")
        time.sleep(every)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo-dir", default=".", help="a checkout that has the tag")
    ap.add_argument("--wait", type=float, default=900, help="seconds to wait for the tag on GitHub")
    ap.add_argument("--dry-run", action="store_true", help="print the notes, publish nothing")
    args = ap.parse_args(argv)
    env = os.environ.get
    tag = env("RELEASE_TAG", "")
    gitea_url, gitea_repo = env("GITEA_URL", "").rstrip("/"), env("GITEA_REPO", "")
    hub_repo, hub_token = env("GITHUB_REPO", ""), env("GITHUB_TOKEN", "")
    hub_url = env("GITHUB_WEB_URL", "https://github.com").rstrip("/")
    hub_api = env("GITHUB_REST_URL", "https://api.github.com").rstrip("/")
    try:
        version = version_of(tag)
        check_version(git(args.repo_dir, "show", f"{tag}:backend/pyproject.toml"), version)
        notes = notes_for(git(args.repo_dir, "show", f"{tag}:CHANGELOG.md"), version)
        gitea_notes = link_files(notes, f"{gitea_url}/{gitea_repo}/src/tag/{tag}")
        hub_notes = link_files(notes, f"{hub_url}/{hub_repo}/blob/{tag}")
        title = f"Agent HQ {version}"
        if args.dry_run:
            print(f"# {title}, on Gitea\n\n{gitea_notes}")
            if hub_repo:
                print(f"\n# {title}, on GitHub\n\n{hub_notes}")
            return 0
        print("Gitea:", publish(f"{gitea_url}/api/v1/repos/{gitea_repo}", env("GITEA_TOKEN", ""),
                                tag, title, gitea_notes))
        if not hub_repo:
            print("GitHub: skipped (the RELEASE_GITHUB_REPO variable isn't set)")
            return 0
        if not hub_token:
            raise ReleaseError("RELEASE_GITHUB_REPO is set, but the RELEASE_GITHUB_TOKEN secret isn't")
        api = f"{hub_api}/repos/{hub_repo}"
        wait_for_tag(api, hub_token, tag, git(args.repo_dir, "rev-parse", f"refs/tags/{tag}").strip(),
                     args.wait)
        # legacy: GitHub picks Latest by version and date, so a 1.0.1 after 1.1.0 doesn't take it.
        print("GitHub:", publish(api, hub_token, tag, title, hub_notes, {"make_latest": "legacy"}))
    except ReleaseError as e:
        print(f"RELEASE FAILED: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
