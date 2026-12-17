"""Which version of Agent HQ this is.

The version number lives in one place, backend/pyproject.toml. The image build also writes
/app/build-info (see the Dockerfile): the commit it was built from and the release tags on
that commit. A build of a release shows as 1.0.0; a build of anything else says which commit
it is, 1.0.0+ee1f6e6, so a problem report names the code that was running. Without build
info (running from source, or an image built from a downloaded archive) only the number shows.
"""

from __future__ import annotations

import tomllib
from importlib import metadata
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent  # backend/ in a checkout, /app in the image


def read_number(root: Path = _ROOT) -> str:
    """The version number from pyproject.toml, else from the installed package."""
    try:
        return tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        pass
    try:
        return metadata.version("agent-hq")
    except metadata.PackageNotFoundError:
        return "unknown"


def describe(root: Path = _ROOT) -> str:
    """1.0.0 for a release, 1.0.0+<commit> for a build of any other commit."""
    number = read_number(root)
    try:
        lines = (root / "build-info").read_text(encoding="utf-8").splitlines()
    except OSError:
        return number
    commit = lines[0].strip() if lines else ""
    tags = lines[1].split() if len(lines) > 1 else []
    if not commit or f"v{number}" in tags:
        return number
    return f"{number}+{commit}"


VERSION = describe()
