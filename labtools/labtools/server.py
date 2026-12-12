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


# Where Agent HQ puts this server's token when it looks after it (TOKEN_FROM_AGENT_HQ=1): hq
# writes the file into this container only, through the Docker API, so no other container
# can read it (docs/tools.md#tool-server-tokens).
TOKEN_FILE = os.environ.get("AGENT_HQ_TOKEN_FILE", "/tmp/agent-hq-token")
STATUS_PATH = "/agent-hq/token"


def _managed_by_agent_hq() -> bool:
    return os.environ.get("TOKEN_FROM_AGENT_HQ", "").lower() in ("1", "true", "yes", "on")


class BearerToken:
    """ASGI middleware: answer 401 to any HTTP request without "Authorization: Bearer <token>".
    Agent HQ sends the header (Settings -> Tool servers -> Headers), so only it can call these tools;
    anything else that can reach this container (a desktop, a workbench) can't use them to get
    around your approvals. Pure ASGI, so MCP's streamed responses pass through untouched.

    The token is either fixed (from the environment) or, with TOKEN_FROM_AGENT_HQ=1, the one
    Agent HQ writes to TOKEN_FILE; until that file exists every call is refused with 503.
    GET /agent-hq/token (no token needed) tells Agent HQ which it is, and whether the header it
    sent matches; it never shows the token."""

    def __init__(self, app, token: str = "", token_file: str | None = None) -> None:
        self.app = app
        self.fixed = f"Bearer {token}".encode() if token else b""
        self.token_file = token_file
        self._file_token = b""
        self._file_mtime = None

    def expected(self) -> bytes:
        if self.fixed:
            return self.fixed
        if not self.token_file:
            return b""
        try:
            mtime = os.stat(self.token_file).st_mtime_ns
        except OSError:
            self._file_token, self._file_mtime = b"", None
            return b""
        if mtime != self._file_mtime:
            try:
                with open(self.token_file, "rb") as f:
                    tok = f.read().strip()
            except OSError:
                tok = b""
            self._file_token = b"Bearer " + tok if tok else b""
            self._file_mtime = mtime
        return self._file_token

    async def _reply(self, send, status: int, body: bytes, ctype: bytes = b"text/plain", extra=()) -> None:
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", ctype), *extra]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        got = next((v for k, v in scope.get("headers") or () if k == b"authorization"), b"")
        want = self.expected()
        if scope.get("path") == STATUS_PATH and scope.get("method") == "GET":
            import json as _json
            source = "env" if self.fixed else ("file" if want else "none")
            body = {"source": source, "managed": bool(self.token_file) and not self.fixed,
                    "authorized": bool(want) and hmac.compare_digest(got, want)}
            return await self._reply(send, 200, _json.dumps(body).encode(), b"application/json")
        if not want:
            return await self._reply(send, 503, b"This tool server is waiting for its token from Agent HQ.\n")
        if not hmac.compare_digest(got, want):
            client = scope.get("client") or ("", 0)
            report_to_sentry("rejected", peer=client[0], method=scope.get("method", ""),
                             path=scope.get("path", ""), reason="wrong token" if got else "no token")
            return await self._reply(send, 401, b"This tool server needs its bearer token.\n",
                                     extra=[(b"www-authenticate", b"Bearer")])
        await self.app(scope, receive, send)


def token_middleware(token: str, managed: bool | None = None) -> list:
    """The middleware for mcp.run(): a fixed token from the environment, else the one Agent HQ
    looks after (TOKEN_FROM_AGENT_HQ=1), else no check at all (with a warning)."""
    from starlette.middleware import Middleware
    if token:
        return [Middleware(BearerToken, token=token)]
    if _managed_by_agent_hq() if managed is None else managed:
        print(f"token: waiting for Agent HQ to give this server its token ({TOKEN_FILE})", flush=True)
        return [Middleware(BearerToken, token_file=TOKEN_FILE)]
    print("warning: no bearer token set, so anything that can reach this server can call its tools", flush=True)
    report_to_sentry("no_token")
    return []


def main() -> None:
    mcp = from_env()
    mcp.run(transport="http", host="0.0.0.0", port=int(env("LABTOOLS_PORT", "8820")),
            middleware=token_middleware(env("LABTOOLS_TOKEN", "")))


if __name__ == "__main__":
    main()
