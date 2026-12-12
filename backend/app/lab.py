"""Lab tools instances run from the UI (docs/labtools.md).

A lab tools instance is one container of the labtools image (labtools/) serving the
integrations you pick, with read or write access and credentials of its own. It is a
resource of kind "lab" (app/resources.py): Agent HQ creates its container through the
Docker API, registers its tool server, and gives it to the agents you choose, like a
desktop, workbench or package server.

* **Per instance** (Resource.lab): the integrations, read or write, the credentials its
  integrations need (encrypted at rest, except user names) and its bearer token
  (encrypted). Changing any of them recreates its container.
* **Lab setup** (SystemSetting "lab"), shared by every instance: the inventory (YAML, no
  secrets), your CA certificate, the SSH key pair Agent HQ made for the ssh integration
  (private half encrypted) and known_hosts. Saving it recreates every instance Agent HQ
  runs. Each container gets them as environment variables, which labtools writes to files
  on its tmpfs at start (labtools/labtools/materialize.py), so its root file system stays
  read-only and nothing is mounted from the host.
* **Networks**: the internal tools network (as its name, so hq and the workers reach it at
  http://<name>:8820/mcp, and desktops and workbenches can't) and tools-out, its way to
  your lab.
* **Host keys**: Scan host keys runs `python -m labtools.hostkeys` in a short-lived container
  of the same image on tools-out, and shows you each host's fingerprint. Only the keys you
  confirm go into known_hosts.
* **Instances you ran from deploy/lab/compose.example.yml** are found and imported like
  compose desktops (their integrations, access and credentials are read from the container;
  the inventory, CA, SSH key and known_hosts are copied from it when Lab setup has none),
  and Take over replaces each with a container Agent HQ runs.
"""

from __future__ import annotations

import io
import json
import logging
import re
import secrets
import tarfile
from pathlib import Path
from typing import Any

import yaml
from fastapi import HTTPException
from sqlmodel import Session, select

from . import resources as rs
from .config import settings
from .models import Resource, SystemSetting, ToolServer, _now
from .webhooks import SEALED, seal, unseal

log = logging.getLogger("agent_hq.lab")

LAB = "lab"
LAB_MCP_PORT = 8820
SETTING = "lab"
ACCESS = ("read", "write")
NAME_RE = re.compile(r"^[a-z][a-z0-9-]{1,40}$")
FILES_DIR = "/tmp/labtools"
SENTRY_DIR = "/var/log/agent-hq-sentry"

# What each integration does, and the credentials it reads from the environment (labtools/
# labtools/integrations.py; tests/test_lab_resources.py checks the names match). Fields not
# marked secret are stored as they are, so the page can show them.
INTEGRATIONS: dict[str, dict[str, Any]] = {
    "mikrotik": {"summary": "MikroTik RouterOS devices: health, interfaces, neighbors, logs, Wi-Fi clients",
                 "fields": [("MIKROTIK_USER", "User", False), ("MIKROTIK_PASSWORD", "Password", True)]},
    "snmp": {"summary": "Switches over SNMP (read-only): health and interfaces",
             "fields": [("SNMP_COMMUNITY", "Community (v2c)", True), ("SNMP_USER", "User (v3)", False),
                        ("SNMP_AUTH_KEY", "Auth key (v3)", True), ("SNMP_PRIV_KEY", "Privacy key (v3)", True)]},
    "dns": {"summary": "Technitium DNS: status, lookups, cache flush",
            "fields": [("TECHNITIUM_TOKEN", "API token", True)]},
    "dhcp": {"summary": "Kea DHCP: pools, leases, lease delete",
             "fields": [("KEA_USER", "User (if basic auth)", False), ("KEA_PASSWORD", "Password", True)]},
    "probes": {"summary": "Ping and port checks", "fields": []},
    "proxmox": {"summary": "Proxmox VE: nodes, guests, storage, tasks, backups, guest power",
                "fields": [("PROXMOX_TOKEN", "API token (user@realm!id=secret)", True)]},
    "truenas": {"summary": "TrueNAS SCALE: pools, datasets, jobs, services",
                "fields": [("TRUENAS_API_KEY", "API key", True)]},
    "zabbix": {"summary": "Zabbix: problems, hosts, acknowledge",
               "fields": [("ZABBIX_TOKEN", "API token", True)]},
    "prometheus": {"summary": "Prometheus and Alertmanager: queries, alerts, targets, silences",
                   "fields": [("PROMETHEUS_TOKEN", "Prometheus token (optional)", True),
                              ("ALERTMANAGER_TOKEN", "Alertmanager token (optional)", True)]},
    "graylog": {"summary": "Graylog: log search and events",
                "fields": [("GRAYLOG_TOKEN", "Access token", True)]},
    "gitea": {"summary": "Gitea: Actions runs and logs, issues, pull requests; write: comment, rerun",
              "fields": [("GITEA_TOKEN", "Access token", True)]},
    "ssh": {"summary": "Allow-listed service and container restarts over SSH (key from Lab setup)",
            "fields": [("LABTOOLS_SSH_USER", "Default SSH user (agent-hq if empty)", False)]},
}

# The one-click starter set: the four instances of deploy/lab/compose.example.yml.
STARTERS = [
    {"name": "lab-network", "integrations": ["mikrotik", "snmp", "dns", "dhcp", "probes"], "access": "read",
     "description": "Network devices, DNS, DHCP and probes (read-only)"},
    {"name": "lab-systems", "integrations": ["proxmox", "truenas", "gitea"], "access": "read",
     "description": "Hypervisors, storage and Gitea (read-only)"},
    {"name": "lab-monitoring", "integrations": ["zabbix", "prometheus", "graylog"], "access": "read",
     "description": "Monitoring and logs (read-only)"},
    {"name": "lab-ops", "integrations": list(INTEGRATIONS), "access": "write",
     "description": "Every integration, read and write: each change asks you first"},
]

# Inventory sections labtools knows (deploy/lab/inventory.example.yaml): lists of named
# devices or hosts, and single services with a url.
LIST_SECTIONS = {"mikrotik": "host", "snmp": "host", "ssh_hosts": "host"}
MAP_SECTIONS = ("technitium", "kea", "proxmox", "truenas", "prometheus", "zabbix", "graylog", "gitea")


def plain_names() -> set[str]:
    return {n for i in INTEGRATIONS.values() for n, _, secret in i["fields"] if not secret}


def field_names(integrations: list[str]) -> list[str]:
    return [n for i in integrations for n, _, _ in INTEGRATIONS.get(i, {}).get("fields", [])]


def check_integrations(names: list[str]) -> list[str]:
    names = [n.strip().lower() for n in names if n.strip()]
    if names == ["all"]:
        return list(INTEGRATIONS)
    unknown = [n for n in names if n not in INTEGRATIONS]
    if unknown:
        raise HTTPException(422, f"unknown integration(s): {', '.join(unknown)}")
    if not names:
        raise HTTPException(422, "pick at least one integration")
    return [n for n in INTEGRATIONS if n in names]  # in the usual order


def check_access(access: str) -> str:
    if access not in ACCESS:
        raise HTTPException(422, "access must be read or write")
    return access


def seal_credentials(env: dict[str, str], integrations: list[str], saved: dict[str, str] | None = None) -> dict[str, str]:
    """Credentials for these integrations only: secrets encrypted, user names as they are.
    An empty value drops the variable; a value sent back still encrypted keeps it."""
    allowed, plain, saved = set(field_names(integrations)), plain_names(), saved or {}
    out = {}
    for k, v in (env or {}).items():
        k = k.strip()
        if k not in allowed:
            raise HTTPException(422, f"{k} isn't a setting of {', '.join(integrations)}")
        v = v if isinstance(v, str) else ""
        if not v.strip():
            continue
        out[k] = v if (k in plain or v.startswith(SEALED)) else seal(v)
    return out


# --------------------------------------------------------------------------- lab setup


def get_setup() -> dict[str, Any]:
    from . import db

    with db.session() as s:
        row = s.get(SystemSetting, SETTING)
        return dict(row.value or {}) if row else {}


def save_setup(s: Session, **values: Any) -> dict[str, Any]:
    row = s.get(SystemSetting, SETTING) or SystemSetting(key=SETTING, value={})
    row.value = {**(row.value or {}), **values}
    s.add(row)
    return dict(row.value)


def example_inventory() -> str:
    """deploy/lab/inventory.example.yaml: from the checkout in tests and development, from
    next to the app in the image (the Dockerfile copies it)."""
    here = Path(__file__).resolve()
    for p in (here.parents[2] / "deploy" / "lab" / "inventory.example.yaml",
              here.parent / "lab_inventory.example.yaml"):
        if p.exists():
            return p.read_text()
    return "# See docs/labtools.md for what goes here.\n"


def setup_view(setup: dict[str, Any] | None = None) -> dict[str, Any]:
    """Lab setup as the page shows it: never the private key."""
    st = get_setup() if setup is None else setup
    return {"inventory": st.get("inventory") or "", "ca_pem": st.get("ca_pem") or "",
            "ssh_public": st.get("ssh_public") or "", "has_ssh_key": bool(st.get("ssh_private")),
            "known_hosts": st.get("known_hosts") or "", "example": example_inventory(),
            "ssh_hosts": ssh_targets(st.get("inventory") or "")}


def check_inventory(text: str) -> tuple[dict[str, Any], list[str]]:
    """The inventory parsed, and warnings; 422 when labtools couldn't use it."""
    try:
        data = yaml.safe_load(text or "") or {}
    except yaml.YAMLError as e:
        raise HTTPException(422, f"the inventory isn't valid YAML: {e}") from e
    if not isinstance(data, dict):
        raise HTTPException(422, "the inventory must be a mapping of sections (mikrotik:, proxmox:, ...)")
    warnings = []
    for key, value in data.items():
        if key in LIST_SECTIONS:
            if not isinstance(value, list) or not all(isinstance(x, dict) for x in value):
                raise HTTPException(422, f"{key}: must be a list of entries (- name: ..., host: ...)")
            names = []
            for x in value:
                if not x.get("name") or not x.get(LIST_SECTIONS[key]):
                    raise HTTPException(422, f"{key}: every entry needs a name and a {LIST_SECTIONS[key]}")
                names.append(str(x["name"]).lower())
            if dupes := sorted({n for n in names if names.count(n) > 1}):
                raise HTTPException(422, f"{key}: {', '.join(dupes)} listed twice")
        elif key in MAP_SECTIONS:
            if not isinstance(value, dict) or not value.get("url"):
                raise HTTPException(422, f"{key}: needs a url")
        else:
            warnings.append(f"{key}: not a section lab tools knows, so it is ignored")
    for h in data.get("ssh_hosts") or []:
        if not (h.get("services") or h.get("containers")):
            warnings.append(f"ssh_hosts {h['name']}: lists no services or containers, so nothing there can be restarted")
    return data, warnings


def ssh_targets(text: str) -> list[str]:
    """host or host:port for each ssh_hosts entry (to scan their keys)."""
    try:
        data = yaml.safe_load(text or "") or {}
    except yaml.YAMLError:
        return []
    out = []
    for h in (data.get("ssh_hosts") or []) if isinstance(data, dict) else []:
        if isinstance(h, dict) and h.get("host"):
            port = int(h.get("port") or 22)
            out.append(str(h["host"]) if port == 22 else f"{h['host']}:{port}")
    return list(dict.fromkeys(out))


def check_ca(pem: str) -> str:
    pem = (pem or "").strip()
    if not pem:
        return ""
    if "-----BEGIN CERTIFICATE-----" not in pem:
        raise HTTPException(422, "the CA certificate must be PEM (-----BEGIN CERTIFICATE-----)")
    try:
        from cryptography import x509

        x509.load_pem_x509_certificates(pem.encode())
    except ValueError as e:
        raise HTTPException(422, f"that isn't a certificate: {e}") from e
    return pem + "\n"


_KNOWN = re.compile(r"^(\S+)\s+(ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(256|384|521)|sk-\S+)\s+([A-Za-z0-9+/=]+)(\s.*)?$")


def check_known_hosts(text: str) -> str:
    lines = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if not _KNOWN.match(line):
            raise HTTPException(422, f"not a known_hosts line: {line[:80]}")
        lines.append(line)
    return "\n".join(dict.fromkeys(lines)) + ("\n" if lines else "")


def trust(known_hosts: str, lines: list[str]) -> str:
    """known_hosts with these lines added; a host's older lines of the same key type go."""
    new = check_known_hosts("\n".join(lines)).splitlines()
    replaced = {(ln.split()[0], ln.split()[1]) for ln in new}
    kept = [ln for ln in check_known_hosts(known_hosts).splitlines() if (ln.split()[0], ln.split()[1]) not in replaced]
    return check_known_hosts("\n".join(kept + new))


def make_ssh_key() -> tuple[str, str]:
    """A new Ed25519 key pair: (private key in OpenSSH format, public key line)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                           serialization.PublicFormat.OpenSSH).decode()
    return private, f"{public} agent-hq-labtools"


# --------------------------------------------------------------------------- containers


def image() -> str:
    return settings.labtools_image


def uses_ssh_key(cfg: dict[str, Any]) -> bool:
    return "ssh" in (cfg.get("integrations") or []) and cfg.get("access") == "write"


def container_env(res: Resource, setup: dict[str, Any] | None = None) -> list[str]:
    cfg, st = res.lab or {}, get_setup() if setup is None else setup
    integrations = list(cfg.get("integrations") or [])
    env = [f"LABTOOLS_NAME={res.name}", f"LABTOOLS_INTEGRATIONS={','.join(integrations)}",
           f"LABTOOLS_ACCESS={cfg.get('access') or 'read'}", f"LABTOOLS_TOKEN={unseal(cfg.get('token') or '')}",
           f"LABTOOLS_PORT={LAB_MCP_PORT}", f"LABTOOLS_FILES_DIR={FILES_DIR}", f"SENTRY_REPORT_DIR={SENTRY_DIR}",
           f"TZ={settings.timezone}", "PYTHONDONTWRITEBYTECODE=1"]
    if st.get("inventory"):
        env.append(f"LAB_INVENTORY_YAML={st['inventory']}")
    else:
        env.append(f"LAB_INVENTORY={FILES_DIR}/inventory.yaml")  # none yet: tools say so
    if st.get("ca_pem"):
        env.append(f"LAB_CA_PEM={st['ca_pem']}")
    if uses_ssh_key(cfg) and st.get("ssh_private"):
        env.append(f"LABTOOLS_SSH_KEY_DATA={unseal(st['ssh_private'])}")
        env.append(f"LABTOOLS_SSH_KNOWN_HOSTS_DATA={st.get('known_hosts') or ''}")
    allowed = set(field_names(integrations))
    env += [f"{k}={unseal(v)}" for k, v in (cfg.get("env") or {}).items() if k in allowed]
    return env


def spec(res: Resource, img: str, setup: dict[str, Any] | None = None) -> dict:
    """The container: read-only, no capabilities, on the tools network as its name."""
    from .sentry.deploy import report_volume

    net = settings.tools_network
    return {
        "Image": img,
        "Env": container_env(res, setup),
        "Labels": {rs.LABEL: res.id, "agent-hq.kind": LAB, "agent-hq.name": res.name},
        "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}, "NetworkMode": net,
                       "ReadonlyRootfs": True, "Tmpfs": {"/tmp": "size=16m"}, "CapDrop": ["ALL"],
                       "SecurityOpt": ["no-new-privileges:true"], "NanoCpus": 1_000_000_000,
                       "Memory": 512 * 1024 ** 2, "PidsLimit": 256,
                       "Mounts": [{"Type": "volume", "Source": report_volume(), "Target": SENTRY_DIR}]},
        "NetworkingConfig": {"EndpointsConfig": {net: {"Aliases": [res.name]}}},
    }


def server_url(name: str) -> str:
    return f"http://{name}:{LAB_MCP_PORT}/mcp"


def make_server(s: Session, res: Resource) -> ToolServer:
    token = unseal((res.lab or {}).get("token") or "")
    srv = ToolServer(name=res.name, description=f"{res.name}: lab tools ({', '.join(res.lab.get('integrations') or [])})",
                     url=server_url(res.name), prefix_tools=False, read_only=res.lab.get("access") == "read",
                     headers={"Authorization": seal(f"Bearer {token}")}, resource_id=res.id)
    s.add(srv)
    return srv


def sync_server(s: Session, res: Resource) -> None:
    """Keep the tool server in step with the instance: its token, and Only reads for a read
    instance (a write instance's write tools ask first anyway)."""
    token = unseal((res.lab or {}).get("token") or "")
    for srv in rs.servers_of(s, res.id):
        srv.read_only = res.lab.get("access") == "read"
        srv.description = f"{res.name}: lab tools ({', '.join(res.lab.get('integrations') or [])})"
        if token:
            srv.headers = {**{k: v for k, v in (srv.headers or {}).items() if k.lower() != "authorization"},
                           "Authorization": seal(f"Bearer {token}")}
        s.add(srv)


def taken_names(s: Session) -> set[str]:
    taken = {r.name for r in s.exec(select(Resource)).all()}
    for srv in s.exec(select(ToolServer)).all():
        taken |= {srv.name, rs._host(srv)}
    return taken


def check_name(s: Session, name: str, compose_taken: set[str] = frozenset()) -> str:
    name = (name or "").strip().lower()
    if not NAME_RE.match(name):
        raise HTTPException(422, "name: lower-case letters, digits and dashes, starting with a letter (e.g. lab-network)")
    if rs.NAME_RE.match(name):
        raise HTTPException(422, f"{name} looks like a desktop or workbench name; pick another")
    if name in taken_names(s) or name in compose_taken:
        raise HTTPException(409, f"{name} is already taken")
    return name


async def compose_taken(d: rs.Docker) -> set[str]:
    if not d.enabled:
        return set()
    try:
        return {c["service"] for c in await project_containers(d)}
    except rs.DockerError:
        return set()


async def create(s: Session, *, name: str, integrations: list[str], access: str, env: dict[str, str] | None = None,
                 scope: str = "shared", description: str = "", agent_ids: list[str] | None = None,
                 d: rs.Docker | None = None) -> Resource:
    d = d or rs.docker()
    if scope not in rs.SCOPES:
        raise HTTPException(422, "scope must be dedicated or shared")
    name = check_name(s, name, await compose_taken(d))
    integrations, access = check_integrations(integrations), check_access(access)
    res = Resource(name=name, kind=LAB, scope=scope, description=description,
                   lab={"integrations": integrations, "access": access,
                        "env": seal_credentials(env or {}, integrations),
                        "token": seal(secrets.token_urlsafe(32))})
    s.add(res)
    s.flush()
    make_server(s, res)
    rs.assign(s, res, agent_ids or [])
    await start(res, d)
    s.add(res)
    return res


async def start(res: Resource, d: rs.Docker) -> None:
    """Create and start its container, or say why it couldn't."""
    if not d.enabled:
        res.status = "unknown"
        res.error = ("Agent HQ has no Docker access, so it registered the tool server but created no "
                     "container. See docs/desktops-and-workbenches.md.")
        return
    try:
        if res.container and await d.inspect(res.container):
            await rs.recreate(res, d)
        else:
            await rs.provision(res, d)
    except rs.DockerError as e:
        res.status, res.error = "error", str(e)


async def update(s: Session, res: Resource, *, integrations: list[str] | None = None, access: str | None = None,
                 env: dict[str, str] | None = None, d: rs.Docker | None = None) -> bool:
    """Change an instance; recreates its container when anything changed. True if it did."""
    cfg = dict(res.lab or {})
    before = json.dumps([cfg.get("integrations"), cfg.get("access"), cfg.get("env")], sort_keys=True)
    if integrations is not None:
        cfg["integrations"] = check_integrations(integrations)
    if access is not None:
        cfg["access"] = check_access(access)
    if env is not None or integrations is not None:
        # Credentials of integrations it no longer has are dropped.
        allowed = set(field_names(cfg["integrations"]))
        source = env if env is not None else cfg.get("env") or {}
        cfg["env"] = seal_credentials({k: v for k, v in source.items() if k in allowed}, cfg["integrations"])
    if not cfg.get("token"):
        cfg["token"] = seal(secrets.token_urlsafe(32))
    res.lab = cfg
    sync_server(s, res)
    changed = json.dumps([cfg.get("integrations"), cfg.get("access"), cfg.get("env")], sort_keys=True) != before
    if changed and res.managed and res.container:
        await start(res, d or rs.docker())
    res.updated_at = _now()
    s.add(res)
    return changed


async def recreate_all(s: Session, d: rs.Docker | None = None, *, only_ssh: bool = False) -> list[str]:
    """Recreate every instance Agent HQ runs, after Lab setup changed. Names recreated."""
    d = d or rs.docker()
    done = []
    if not d.enabled:
        return done
    for res in s.exec(select(Resource).where(Resource.kind == LAB)).all():
        if not res.managed or not res.container or (only_ssh and not uses_ssh_key(res.lab or {})):
            continue
        try:
            await rs.recreate(res, d)
            done.append(res.name)
        except rs.DockerError as e:
            res.status, res.error = "error", str(e)
        s.add(res)
    return done


def prepare_take_over(s: Session, res: Resource) -> None:
    """Before replacing a compose instance: give it a token of its own (its compose container
    got one from Agent HQ's token loop) and put it in its tool server's header."""
    cfg = dict(res.lab or {})
    if not cfg.get("token"):
        cfg["token"] = seal(secrets.token_urlsafe(32))
    res.lab = cfg
    sync_server(s, res)


# --------------------------------------------------------------------------- host keys


async def scan_host_keys(targets: list[str], d: rs.Docker | None = None, timeout: float = 60) -> list[dict[str, Any]]:
    """Each host's key, read by `python -m labtools.hostkeys` in a short-lived container."""
    d = d or rs.docker()
    if not targets:
        return []
    if not d.enabled:
        raise rs.DockerError("Agent HQ has no Docker access (set AHQ_DOCKER_URL)")
    img = image()
    if not await d.image_exists(img):
        raise rs.DockerError(f"image {img} isn't on this host yet: run `docker compose --profile images build`")
    name = f"ahq-hostkeys-{secrets.token_hex(4)}"
    body = {"Image": img, "Cmd": ["python", "-m", "labtools.hostkeys", *targets],
            "Env": ["PYTHONDONTWRITEBYTECODE=1"], "Labels": {"agent-hq.kind": "lab-hostkeys"},
            "HostConfig": {"NetworkMode": settings.tools_out_network, "ReadonlyRootfs": True, "Mounts": [],
                           "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges:true"],
                           "Memory": 256 * 1024 ** 2, "PidsLimit": 64}}
    await d.create(name, body)
    try:
        await d.start(name)
        await d.wait(name, timeout=timeout)
        out = await d.logs(name, tail=500)
    finally:
        await d.remove(name)
    results = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                results.append(json.loads(line))
            except ValueError:
                continue
    if not results:
        raise rs.DockerError(f"the host key scan printed nothing useful: {out[-300:] or 'no output'}")
    return results


def mark_known(results: list[dict[str, Any]], known_hosts: str) -> list[dict[str, Any]]:
    """Say for each scanned key whether known_hosts has it, has another key for the host, or not."""
    lines = check_known_hosts(known_hosts).splitlines() if known_hosts else []
    out = []
    for r in results:
        line = r.get("known_hosts")
        if not line:
            out.append({**r, "state": "error"})
            continue
        host, kind = line.split()[0], line.split()[1]
        same = [ln for ln in lines if ln.split()[0] == host and ln.split()[1] == kind]
        state = "known" if line in lines else ("changed" if same else "new")
        out.append({**r, "state": state})
    return out


# --------------------------------------------------------------------------- compose instances


async def project_containers(d: rs.Docker) -> list[dict[str, Any]]:
    """Containers of this compose project that run lab tools: service, container, env."""
    out = []
    for c in await d.project_containers():
        labels = c.get("Labels") or {}
        service = labels.get("com.docker.compose.service", "")
        info = await d.inspect(c["Id"])
        env = dict(x.split("=", 1) for x in ((info or {}).get("Config") or {}).get("Env") or [] if "=" in x)
        if "LABTOOLS_INTEGRATIONS" in env and service:
            out.append({"service": service, "container": (c.get("Names") or ["/" + c["Id"]])[0].lstrip("/"),
                        "env": env})
    return out


def config_from_env(env: dict[str, str]) -> dict[str, Any]:
    """An adopted instance's settings, as its compose file and .env gave them."""
    spec_ = env.get("LABTOOLS_INTEGRATIONS", "")
    names = [n.strip().lower() for n in spec_.split(",") if n.strip()]
    integrations = list(INTEGRATIONS) if names == ["all"] else [n for n in INTEGRATIONS if n in names]
    creds = {k: v for k, v in env.items() if k in set(field_names(integrations)) and v.strip()}
    return {"integrations": integrations or ["probes"],
            "access": env.get("LABTOOLS_ACCESS", "read") if env.get("LABTOOLS_ACCESS") in ACCESS else "read",
            "env": seal_credentials(creds, integrations or ["probes"])}


def _untar_one(data: bytes) -> str | None:
    try:
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            for m in t.getmembers():
                if m.isfile():
                    f = t.extractfile(m)
                    return f.read().decode(errors="replace") if f else None
    except tarfile.TarError:
        return None
    return None


async def import_files(s: Session, d: rs.Docker, container: str, env: dict[str, str]) -> list[str]:
    """Copy the inventory, CA, SSH key and known_hosts out of a compose instance into Lab
    setup, for each one Lab setup doesn't have yet. What was copied."""
    setup, got = get_setup(), {}
    wanted = [("inventory", env.get("LAB_INVENTORY") or "/etc/labtools/inventory.yaml"),
              ("ca_pem", env.get("LAB_CA_FILE") or ""),
              ("ssh_private", env.get("LABTOOLS_SSH_KEY") or ""),
              ("known_hosts", env.get("LABTOOLS_SSH_KNOWN_HOSTS") or "")]
    for key, path in wanted:
        if not path or setup.get(key):
            continue
        try:
            text = _untar_one(await d.get_archive(container, path))
        except rs.DockerError:
            text = None
        if not text or not text.strip():
            continue
        try:
            if key == "inventory":
                check_inventory(text)
            elif key == "ca_pem":
                text = check_ca(text)
            elif key == "known_hosts":
                text = check_known_hosts(text)
            elif key == "ssh_private":
                text = _public_of(text) and text
        except HTTPException:
            continue
        if not text:
            continue
        if key == "ssh_private":
            got["ssh_public"] = _public_of(text)
            text = seal(text)
        got[key] = text
    if got:
        save_setup(s, **got)
    return [k for k in got if k != "ssh_public"]


def _public_of(private: str) -> str:
    """The public key line of an OpenSSH private key, or '' if it isn't one we can read."""
    from cryptography.hazmat.primitives import serialization

    try:
        key = serialization.load_ssh_private_key(private.encode(), password=None)
        pub = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH)
    except (ValueError, TypeError):
        return ""
    return f"{pub.decode()} agent-hq-labtools"


def view(res: Resource) -> dict[str, Any] | None:
    """What the page shows of an instance: never its token; secrets stay encrypted."""
    if res.kind != LAB:
        return None
    cfg = res.lab or {}
    return {"integrations": list(cfg.get("integrations") or []), "access": cfg.get("access") or "read",
            "env": dict(cfg.get("env") or {})}


def catalog() -> list[dict[str, Any]]:
    return [{"name": n, "summary": i["summary"],
             "fields": [{"name": f, "label": label, "secret": secret} for f, label, secret in i["fields"]]}
            for n, i in INTEGRATIONS.items()]


async def starters(s: Session, d: rs.Docker | None = None) -> list[dict[str, Any]]:
    taken = taken_names(s) | await compose_taken(d or rs.docker())
    return [{**x, "taken": x["name"] in taken} for x in STARTERS]
