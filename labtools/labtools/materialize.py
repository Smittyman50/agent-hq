"""Files passed in the environment, for an instance Agent HQ runs from its UI.

An instance made under Settings -> Desktops & workbenches (kind "lab tools") has no files
mounted from the host: Agent HQ hands it the shared inventory, your CA certificate and, for
the ssh integration, the key and known_hosts as environment variables. Before the server
starts, each one is written to a file of its own under /tmp (a tmpfs; the root file system
is read-only) and the variable the rest of the code reads is pointed at it:

    LAB_INVENTORY_YAML              -> LAB_INVENTORY
    LAB_CA_PEM                      -> LAB_CA_FILE
    LABTOOLS_SSH_KEY_DATA           -> LABTOOLS_SSH_KEY          (mode 0600)
    LABTOOLS_SSH_KNOWN_HOSTS_DATA   -> LABTOOLS_SSH_KNOWN_HOSTS

The *_DATA variables are removed from the environment afterwards. An instance run from a
compose file with mounted files sets none of them, and nothing changes for it.
"""

from __future__ import annotations

import os
from pathlib import Path

FILES = (
    ("LAB_INVENTORY_YAML", "LAB_INVENTORY", "inventory.yaml", 0o444),
    ("LAB_CA_PEM", "LAB_CA_FILE", "root_ca.crt", 0o444),
    ("LABTOOLS_SSH_KEY_DATA", "LABTOOLS_SSH_KEY", "id_ed25519", 0o600),
    ("LABTOOLS_SSH_KNOWN_HOSTS_DATA", "LABTOOLS_SSH_KNOWN_HOSTS", "known_hosts", 0o444),
)


def materialize(folder: str | None = None) -> list[str]:
    """Write each *_DATA / *_YAML / *_PEM variable that is set to its file; returns the
    variables it pointed at files."""
    root = Path(folder or os.environ.get("LABTOOLS_FILES_DIR", "/tmp/labtools"))
    done = []
    for source, target, name, mode in FILES:
        data = os.environ.pop(source, None)
        if not data or not data.strip():
            continue
        root.mkdir(parents=True, exist_ok=True)
        path = root / name
        if path.exists():
            path.chmod(0o600)
        path.write_text(data if data.endswith("\n") else data + "\n")
        path.chmod(mode)
        os.environ[target] = str(path)
        done.append(target)
    return done
