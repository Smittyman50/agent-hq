"""A lab tools MCP server, assembled from configuration.

    LABTOOLS_INTEGRATIONS  which integrations to expose, comma-separated, or "all"
                           (mikrotik, snmp, dns, dhcp, probes, proxmox, truenas, zabbix,
                           prometheus, graylog, ssh; see integrations.py)
    LABTOOLS_ACCESS        read (default): read tools only
                           write: read tools plus write tools, each asking first in Agent HQ
    LABTOOLS_NAME          this instance's name (default labtools)
    LABTOOLS_PORT          port for http://0.0.0.0:<port>/mcp (default 8820)
    LABTOOLS_TOKEN         bearer token every request must carry; set the same value as an
                           "Authorization: Bearer <token>" header on the server in Agent HQ
    LAB_INVENTORY          the inventory file (default /etc/labtools/inventory.yaml)

Run several instances from the one image, each with its own integrations, access and
credentials, and give each agent the instances it should have (docs/labtools.md).
"""

from __future__ import annotations

import hmac
import os
from typing import Any

from fastmcp import FastMCP

from . import truenas
from .common import READ_ONLY, env, failsafe, section
from .integrations import INTEGRATIONS, register_network_devices


def parse(spec: str) -> list[str]:
    names = [n.strip().lower() for n in spec.replace(";", ",").split(",") if n.strip()]
    if names == ["all"]:
        return list(INTEGRATIONS)
    unknown = [n for n in names if n not in INTEGRATIONS]
    if unknown:
        raise SystemExit(f"unknown integration(s): {', '.join(unknown)}. Known: {', '.join(INTEGRATIONS)}, or 'all'")
    if not names:
        raise SystemExit(f"set LABTOOLS_INTEGRATIONS (comma-separated: {', '.join(INTEGRATIONS)}, or 'all')")
    return list(dict.fromkeys(names))


def build(integrations: list[str], write: bool = False, name: str = "labtools") -> FastMCP:
    summaries = "; ".join(f"{n}: {INTEGRATIONS[n].summary}" for n in integrations)
    mcp = FastMCP(name, instructions=(
        f"Lab tools ({'read and write' if write else 'read-only'}). {summaries}. "
        "Call capabilities to see what is configured. "
        + ("Write tools change things and ask the user first: check state before and after, "
           "one change at a time." if write else "Nothing here changes anything.")))

    @mcp.tool(annotations=READ_ONLY)
    @failsafe
    async def capabilities() -> dict[str, Any]:
        """What this server is set up for: its integrations and whether each has an inventory
        entry, read or write access and, for write access, what it may act on (protected
        interfaces, SSH allow-lists, TrueNAS services)."""
        out: dict[str, Any] = {"server": name, "access": "write" if write else "read", "integrations": {
            n: {"configured": not INTEGRATIONS[n].inventory or bool(section(INTEGRATIONS[n].inventory)),
                "summary": INTEGRATIONS[n].summary} for n in integrations}}
        if write:
            targets: dict[str, Any] = {}
            if "mikrotik" in integrations:
                targets["mikrotik_protected_interfaces"] = {
                    d["name"]: d.get("protected_interfaces", []) for d in section("mikrotik") or []}
            if "ssh" in integrations:
                targets["ssh_allow_list"] = {h["name"]: {"services": h.get("services", []),
                                                         "containers": h.get("containers", [])}
                                             for h in section("ssh_hosts") or []}
            if "truenas" in integrations:
                targets["truenas_services"] = list(truenas.SERVICES)
            out["write_targets"] = targets
        return out

    kinds = {k for k in ("mikrotik", "snmp") if k in integrations}
    if kinds:
        register_network_devices(mcp, kinds)
    for n in integrations:
        INTEGRATIONS[n].register(mcp, write)
    return mcp


def from_env() -> FastMCP:
    access = env("LABTOOLS_ACCESS", "read").lower()
    if access not in ("read", "write"):
        raise SystemExit("LABTOOLS_ACCESS must be read or write")
    return build(parse(env("LABTOOLS_INTEGRATIONS")), write=access == "write", name=env("LABTOOLS_NAME", "labtools"))


_SENTRY_NAME = env("LABTOOLS_NAME", "labtools")  # this server, in sentry reports
SENTRY_REPORT_DIR = os.environ.get("SENTRY_REPORT_DIR", "")  # e.g. /var/log/agent-hq-sentry


def report_to_sentry(kind: str, **detail) -> None:
    """Append one line for Agent HQ's sentry (docs/sentry.md, rule R1) to
    $SENTRY_REPORT_DIR/<server>.jsonl: a call refused for a missing or wrong token
    ("rejected"), or this server running with no token at all ("no_token"). Best effort:
    nothing is reported when the folder isn't set or can't be written."""
    if not SENTRY_REPORT_DIR:
        return
    import json as _json
    import time as _time
    name = os.environ.get("SENTRY_REPORT_NAME") or _SENTRY_NAME
    path = os.path.join(SENTRY_REPORT_DIR, f"{name}.jsonl")
    try:
        if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
            os.replace(path, path + ".1")  # keep it small; the sentry reads both
        with open(path, "a", encoding="utf-8") as f:
            f.write(_json.dumps({"at": _time.time(), "server": name, "kind": kind, **detail}) + "\n")
    except OSError as e:
        print(f"warning: can't write the sentry report {path}: {e}", flush=True)


class BearerToken:
    """ASGI middleware: answer 401 to any HTTP request without "Authorization: Bearer <token>".
    Agent HQ sends the header (Settings -> Tools -> Headers), so only it can call these tools;
    anything else that can reach this container (a desktop, a workbench) can't use them to get
    around your approvals. Pure ASGI, so MCP's streamed responses pass through untouched."""

    def __init__(self, app, token: str) -> None:
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            got = next((v for k, v in scope.get("headers") or () if k == b"authorization"), b"")
            if not hmac.compare_digest(got, self.expected):
                client = scope.get("client") or ("", 0)
                report_to_sentry("rejected", peer=client[0], method=scope.get("method", ""),
                                 path=scope.get("path", ""), reason="wrong token" if got else "no token")
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": b"This tool server needs its bearer token.\n"})
                return
        await self.app(scope, receive, send)


def token_middleware(token: str) -> list:
    """The middleware for mcp.run(): the token check when a token is set, else nothing."""
    if not token:
        print("warning: no bearer token set, so anything that can reach this server can call its tools", flush=True)
        report_to_sentry("no_token")
        return []
    from starlette.middleware import Middleware
    return [Middleware(BearerToken, token=token)]


def main() -> None:
    mcp = from_env()
    mcp.run(transport="http", host="0.0.0.0", port=int(env("LABTOOLS_PORT", "8820")),
            middleware=token_middleware(env("LABTOOLS_TOKEN", "")))


if __name__ == "__main__":
    main()
