"""Fetch SSH host keys, for Agent HQ's Scan host keys button.

    python -m labtools.hostkeys host[:port] ...

Agent HQ runs this in a short-lived container from the lab tools image, on the tool
servers' own network out to your lab, when you click Scan host keys under Lab setup. It
connects to each host, reads the key the host presents (nothing is logged in to) and prints
one JSON line per host:

    {"host": "dhcp.home.arpa", "port": 22, "known_hosts": "dhcp.home.arpa ssh-ed25519 AAAA...",
     "fingerprint": "SHA256:...", "type": "ssh-ed25519"}
    {"host": "dns.home.arpa", "port": 22, "error": "..."}

Agent HQ shows you the fingerprints, and only the ones you confirm go into known_hosts.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys

_HOST = re.compile(r"^[A-Za-z0-9.-]{1,253}$")


def parse(target: str) -> tuple[str, int]:
    """host, host:port, or [v6 address]:port. Refuses anything that could be an option."""
    raw = target.strip()
    if raw.startswith("["):
        end = raw.find("]")
        host, rest = raw[1:end], raw[end + 1:]
        port = int(rest[1:]) if rest.startswith(":") else 22
        if end < 0 or not re.match(r"^[0-9a-fA-F:]+$", host):
            raise ValueError(f"{target!r} isn't a host")
    else:
        host, _, p = raw.partition(":")
        port = int(p) if p else 22
        if not _HOST.match(host) or host.startswith("-"):
            raise ValueError(f"{target!r} isn't a host")
    if not 0 < port < 65536:
        raise ValueError(f"{target!r} has no valid port")
    return host, port


def known_hosts_name(host: str, port: int) -> str:
    if port == 22:
        return host
    return f"[{host}]:{port}"


async def scan(target: str, timeout: float = 10) -> dict:
    import asyncssh

    try:
        host, port = parse(target)
    except ValueError as e:
        return {"host": target, "port": 0, "error": str(e)}
    try:
        key = await asyncio.wait_for(asyncssh.get_server_host_key(host, port), timeout)
    except Exception as e:  # unreachable, refused, not SSH: say so per host
        return {"host": host, "port": port, "error": str(e) or e.__class__.__name__}
    if key is None:
        return {"host": host, "port": port, "error": "the host presented no key"}
    line = key.export_public_key("openssh").decode().strip().split()
    return {"host": host, "port": port, "type": line[0],
            "known_hosts": f"{known_hosts_name(host, port)} {line[0]} {line[1]}",
            "fingerprint": key.get_fingerprint("sha256")}


async def main(targets: list[str]) -> int:
    results = await asyncio.gather(*(scan(t) for t in targets))
    for r in results:
        print(json.dumps(r), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
