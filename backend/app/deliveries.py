"""What happens to a file between an agent's tool call and your chat. All of it is code: none
of it depends on the agent's instructions or judgement.

1. **Launch check** (AgentDef.launch_check: off, flag, block; the UI calls the last two Warn me
   and Send back to fix). A program sent from a workbench
   is built and started there first (workbench/launch_check.py). With block, one that doesn't
   start goes back to the agent with the error and isn't attached; after MAX_REFUSALS tries it
   goes through, marked. With flag it always goes through, marked. A program whose window
   stays one still picture is sent back once with block, since some are meant to be still:
   sent again, it goes through, marked. The mark is
   Attachment.launch, set here, never by the agent.
2. **Names** (unique_name). A name agents already gave a file in this conversation isn't used
   again: the next galactica.zip arrives as galactica-v2.zip. The very same bytes aren't
   attached twice: the agent is told nothing changed.
3. **One file per thing** (replaced_by). Sent again before its reply is out, a file replaces
   the earlier try.
4. **Bundling** (fold). More than AHQ_BUNDLE_FILES (2) loose files from one run become one
   zip, with their folders kept, as they're sent. Pictures stay on their own, since the chat
   shows them, and go into the zip as well when it holds code; archives the agent made stay
   as they are.

Once all are sent, a README among them is compared with the rest (app/readme_check.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import re
import threading
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from sqlmodel import select

from . import attachments as att
from . import db
from .config import settings
from .models import Attachment, Thread

log = logging.getLogger("agent_hq.deliveries")

LAUNCH_MODES = ("off", "flag", "block")
MAX_REFUSALS = 3
MEDIA = ("image", "video")  # shown or played as they are: not packed into a zip by themselves
LAUNCH_TIMEOUT = 1800       # two builds (Rust's may take 10 minutes each), Wine's first setup and the runs
PROGRAM_EXT = (".py", ".go", ".rs")  # source the launch check starts
# A zip of these with pictures beside them is a project that needs its pictures.
CODE_EXT = {".html", ".htm", ".css", ".js", ".ts", ".tsx", ".jsx", ".py", ".go", ".rs", ".c", ".cpp", ".h",
            ".cs", ".java", ".kt", ".rb", ".php", ".lua", ".swift", ".dart", ".sh", ".ps1"}
# Folder names that say nothing about what's in them.
PLAIN_FOLDERS = {"out", "output", "outputs", "dist", "build", "src", "files", "inbox", "tmp", "work", "app",
                 "project", "release", "bin"}
_VERSION = re.compile(r"-v(\d+)$", re.I)
# One delivery at a time, so two files sent in the same response can't take the same name or
# both miss that they make a bundle.
_lock = threading.Lock()


# --------------------------------------------------------------------------- names


def split_name(name: str) -> tuple[str, str]:
    """("game", ".tar.gz"): the name without its extension, and the extension."""
    for ext in att.ARCHIVES:
        if name.lower().endswith(ext) and len(name) > len(ext):
            return name[: -len(ext)], name[-len(ext):]
    p = PurePosixPath(name)
    return (p.stem, p.suffix) if p.suffix else (name, "")


def _key(name: str) -> str:
    """What two names are compared by: game.zip and game.tar.gz are the same thing."""
    stem, archive = att._stem(name)
    return f"{stem} (archive)" if archive else name.lower()


def unique_name(name: str, taken: set[str]) -> str:
    """`name`, or its next version when it's taken (a set of _key()s)."""
    if _key(name) not in taken:
        return name
    stem, ext = split_name(name)
    m = _VERSION.search(stem)
    stem, n = (stem[: m.start()], int(m.group(1)) + 1) if m else (stem, 2)
    while _key(f"{stem}-v{n}{ext}") in taken:
        n += 1
    return f"{stem}-v{n}{ext}"


def clean_path(path: str, thread_id: str, name: str = "") -> str:
    """A file's place in the agent's workspace, for the bundle: no leading /, no .., and
    ending in the name it was sent under."""
    p = (path or "").replace("\\", "/")
    p = p.removeprefix(f"/work/chats/{thread_id}/").removeprefix("/work/")
    parts = [x for x in p.split("/") if x not in ("", ".", "..", "~")]
    if name:
        parts = [*parts[:-1], att._safe_name(name)]
    return "/".join(parts)


# --------------------------------------------------------------------------- delivering


@dataclass
class Delivery:
    """What became of a file an agent sent, for the tool result."""

    att: Attachment
    asked: str = ""                                          # the name it was sent under
    replaced: list[Attachment] = field(default_factory=list)
    bundled: list[str] = field(default_factory=list)         # it's now part of a zip with these
    same_as: bool = False                                    # nothing new: att is the earlier file

    def result(self) -> dict[str, Any]:
        a = self.att
        out: dict[str, Any] = {"attached": not self.same_as, "attachment": att.ref(a.id), "name": a.name,
                               "size": att.human_size(a.size)}
        if self.same_as:
            out["note"] = (f"Not attached: this is byte for byte {a.name}, which is already in this "
                           "conversation. If you meant to change it, the change isn't in this file. "
                           "Otherwise refer to it by that name.")
            return out
        note = "It will appear with your reply (or your result). Mention it briefly."
        if self.bundled:
            out["bundled"] = self.bundled
            note = (f"Agent HQ packed the {len(self.bundled)} files you sent in this task into {a.name}, "
                    "so the user gets one download. Files you send from now on are added to it. Mention "
                    "only the zip, by that name.")
        elif self.asked and a.name != self.asked:
            note += (f" It was renamed from {self.asked}, because a file of that name was already sent "
                     f"in this conversation. Call it {a.name}.")
        if self.replaced and not self.bundled:
            out["replaced"] = [f"{x.name} ({att.ref(x.id)})" for x in self.replaced]
            note += (" It replaces the earlier version you sent in this task, which is gone; mention "
                     "only this one.")
        if a.launch and a.launch.get("status") == "failed":
            note += (" It's marked 'Failed launch check' for the user: tell them it didn't start, and "
                     "with what error.")
        elif a.launch and a.launch.get("status") == "still":
            note += (" It's marked 'Starts, but nothing moves' for the user: " + launch_text(a.launch)
                     + ". Unless it's meant to be a still picture, it's frozen: find out why and send it "
                       "again. Either way, tell the user.")
        elif a.launch and a.launch.get("status") == "unchecked":
            note += (" It's marked as not fully launch checked: " + launch_text(a.launch)
                     + ". Tell the user what wasn't tried.")
        out["note"] = note
        return out


def _rows(s, thread_id: str) -> list[Attachment]:
    """Every file agents gave this conversation, oldest first."""
    return list(s.exec(select(Attachment).where(Attachment.thread_id == thread_id, Attachment.source != "user")
                       .order_by(Attachment.created_at)).all())


def _pending(a: Attachment, job_id: str | None) -> bool:
    """Sent by this run, and not on a message yet: it can still be replaced or packed."""
    return bool(job_id) and a.job_id == job_id and a.message_id is None


def replaced_by(old: Attachment, *, name: str, sha256: str, path: str) -> bool:
    """Whether a new file is another try at `old` (both pending in the same run)."""
    if old.bundle:
        return False
    same_name = old.name.lower() == name.lower() or (
        bool(old.path) and PurePosixPath(old.path).name.lower() == PurePosixPath(path or name).name.lower())
    # Two files of one name in different folders (a/__init__.py, b/__init__.py) are two files.
    apart = bool(old.path and path) and old.path != path
    if att._stem(old.name)[1]:
        return same_name or (bool(old.sha256) and old.sha256 == sha256) or _key(old.name) == _key(name)
    if same_name:
        return not apart
    return bool(old.sha256) and old.sha256 == sha256


def deliver(thread_id: str, name: str, data: bytes, *, source: str, agent_id: str | None, job_id: str | None,
            path: str = "", launch: dict | None = None) -> Delivery:
    """Store a file an agent sends. Raises AttachmentError. Runs off the event loop."""
    name = att._safe_name(name)
    path = clean_path(path or name, thread_id, name)
    sha = hashlib.sha256(data).hexdigest()
    with _lock:
        with db.session() as s:
            rows = _rows(s, thread_id)
        for a in rows:
            if a.sha256 == sha and not _pending(a, job_id):
                return Delivery(a, asked=name, same_as=True)
        mine = [a for a in rows if _pending(a, job_id)]
        gone = [a for a in mine if replaced_by(a, name=name, sha256=sha, path=path)]
        skip = {a.id for a in gone}
        final = unique_name(name, {_key(a.name) for a in rows if a.id not in skip})
        new = att.store(thread_id, final, data, source=source, agent_id=agent_id, job_id=job_id,
                        path=path, launch=launch)
        _delete(gone)
        zipped = None
        try:
            zipped = fold(thread_id, job_id)
        except Exception:  # loose files are better than none
            log.exception("couldn't pack the files of job %s", job_id)
        if zipped is not None and new.kind not in MEDIA:
            if any(m["path"] == path for m in zipped.bundle or []):
                return Delivery(zipped, asked=name, bundled=[m["path"] for m in zipped.bundle or []])
        return Delivery(new, asked=name, replaced=gone)


def _delete(rows: list[Attachment]) -> None:
    if not rows:
        return
    with db.session() as s:
        for a in rows:
            if (row := s.get(Attachment, a.id)) is not None:
                s.delete(row)
        s.commit()


# --------------------------------------------------------------------------- bundling


def count(job_id: str | None) -> int:
    """Files this run has sent so far, those inside its zip included."""
    return sum(len(a.bundle) if a.bundle else 1 for a in att.made_by_job(job_id))


def _is_archive(a: Attachment) -> bool:
    return att._stem(a.name)[1]


def bundle_name(paths: list[str], title: str) -> str:
    """The folder the files share, when it has a telling name, else the chat's title."""
    folders = [p.split("/")[:-1] for p in paths]
    common: list[str] = []
    for level in zip(*folders):
        if len(set(level)) > 1:
            break
        common.append(level[0])
    for part in reversed(common):
        if part.lower() not in PLAIN_FOLDERS:
            return part
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")[:40].strip("-")
    return slug if slug and slug != "new-chat" else "files"


def _inside(paths: list[str]) -> dict[str, str]:
    """Each file's name in the zip: its path without the folders every file shares."""
    folders = [p.split("/")[:-1] for p in paths]
    shared = 0
    for level in zip(*folders):
        if len(set(level)) > 1:
            break
        shared += 1
    return {p: "/".join(p.split("/")[shared:]) for p in paths}


def fold(thread_id: str, job_id: str | None) -> Attachment | None:
    """Pack this run's loose files into its zip. Returns the zip, or None when there's none."""
    limit = settings.bundle_files
    if not job_id or limit <= 0:
        return None
    mine = att.made_by_job(job_id)
    old = next((a for a in mine if a.bundle), None)
    loose = [a for a in mine if not a.bundle and not _is_archive(a) and a.kind not in MEDIA]
    if not loose and old is not None:
        loose = []  # a picture was added: it may belong in the zip
    elif old is None and len(loose) <= limit:
        return None
    files: dict[str, tuple[bytes, dict | None]] = {}
    if old is not None:
        with zipfile.ZipFile(io.BytesIO(old.data)) as z:
            for m in old.bundle or []:
                files[m["path"]] = (z.read(m["inside"]), m.get("launch"))
    for a in loose:
        files[a.path or a.name] = (a.data, a.launch)
    if any(PurePosixPath(p).suffix.lower() in CODE_EXT for p in files):
        for a in mine:
            if a.kind in MEDIA:
                files[a.path or a.name] = (a.data, None)
    if old is not None and not loose and set(files) == {m["path"] for m in old.bundle or []}:
        return old
    paths = sorted(files)
    inside = _inside(paths)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for p in paths:
            info = zipfile.ZipInfo(inside[p], (1980, 1, 1, 0, 0, 0))  # same files, same bytes
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            z.writestr(info, files[p][0])
    data = buf.getvalue()
    if len(data) > settings.attachment_max_bytes:
        log.info("job %s: %d files stay loose, their zip would be over the size limit", job_id, len(paths))
        return None
    with db.session() as s:
        thread = s.get(Thread, thread_id)
        used = {a.id for a in loose} | ({old.id} if old else set())
        taken = {_key(a.name) for a in _rows(s, thread_id) if a.id not in used}
    last = (loose or [old])[-1]
    made = att.store(thread_id, unique_name(bundle_name(paths, thread.title if thread else "") + ".zip", taken),
                     data, source=last.source, agent_id=last.agent_id, job_id=job_id, mime="application/zip",
                     launch=worst([files[p][1] for p in paths]),
                     bundle=[{"path": p, "inside": inside[p], "size": len(files[p][0]), "launch": files[p][1]}
                             for p in paths])
    _delete([*loose, *([old] if old else [])])
    return made


# --------------------------------------------------------------------------- launch check


def worst(checks: list[dict | None]) -> dict | None:
    """The launch check of several files together: the worst one's."""
    order = {"failed": 0, "still": 1, "unchecked": 2, "passed": 3}
    real = [c for c in checks if c and c.get("status") in order]
    return min(real, key=lambda c: order[c["status"]]) if real else None


def launch_text(launch: dict) -> str:
    return "; ".join(f"{t['target']}: {t['detail']}" for t in launch.get("targets") or []) \
        or launch.get("detail") or launch.get("status", "")


def unchecked(why: str) -> dict:
    return {"status": "unchecked", "program": "", "targets": [], "detail": why}


async def launch_check(srv, path: str, chat: str | None) -> dict | None:
    """Ask the workbench whether the program in a file starts. None: nothing to start.
    When the check itself can't run, the file is sent marked as not checked."""
    from .telemetry import finish_launch_span, launch_span

    with launch_span(path) as span:
        found = await _launch_check(srv, path, chat)
        finish_launch_span(span, found)
        return found


async def _launch_check(srv, path: str, chat: str | None) -> dict | None:
    try:
        r = await asyncio.wait_for(att._call(srv, "ahq_launch_check", {"path": path}, chat), LAUNCH_TIMEOUT)
    except Exception as e:
        log.warning("launch check of %s on %s didn't run: %s", path, getattr(srv, "name", "?"), e)
        old = "unknown tool" in str(e).lower() or "not found" in str(e).lower()
        return unchecked("the workbench needs a Recreate before it can check programs" if old
                         else "the check couldn't run")
    if r.get("error") or r.get("status") in (None, "none"):
        return None
    return {k: r.get(k) for k in ("status", "program", "targets")} | ({"untried": True} if r.get("untried") else {})


async def refuse(r, job_id: str | None, step: str, status: str = "failed") -> bool:
    """Count a launch check that went wrong; True while the file should go back to the agent:
    MAX_REFUSALS times when it failed, once when its window stays still or its keys were
    never tried. Files sent in the same response count once: six files of one broken project
    are one try."""
    if not job_id:
        return False
    once = status in ("still", "untried")
    key = f"ahq:launch:{job_id}" + (f":{status}" if once else "")
    await r.sadd(key, step)
    await r.expire(key, 7 * 24 * 3600)
    return int(await r.scard(key)) <= (1 if once else MAX_REFUSALS)


def problem(launch: dict | None) -> str:
    """Why a checked program should go back to the agent: "failed", "still", "untried" or ""."""
    if not launch:
        return ""
    return launch["status"] if launch["status"] in ("failed", "still") else "untried" if launch.get("untried") else ""


def refusal(name: str, launch: dict) -> dict[str, Any]:
    if problem(launch) == "untried":
        return {"attached": False, "launch_check": "untried", "program": launch.get("program"),
                "error": f"{name} was not sent: the program in it starts, but it's worked with keys, and nobody has "
                         "pressed any since its code last changed.",
                "next": "Use try_in_terminal on your workbench: start the program, press each of its controls, and "
                        "check on the screen that each does what it should. A self-test that calls functions directly, "
                        "or keys piped into it, skips the code that reads keys. Fix what's wrong, then send it again. "
                        "If it can only run on another system, say in your reply which controls nobody has tried, and "
                        "send it again: it goes through the second time."}
    if launch.get("status") == "still":
        still = [t for t in launch.get("targets") or [] if t["status"] == "still"]
        return {"attached": False, "launch_check": "still", "program": launch.get("program"),
                "error": f"{name} was not sent: the program in it looks frozen. "
                         + " ".join(f"On {t['target']} it {t['detail']}." for t in still),
                "output": {t["target"]: t["output"] for t in still if t.get("output")},
                "next": "Agent HQ started it on a virtual screen, let the picture settle, then pressed "
                        + "Enter, Space, the arrows, Tab, A and D. If it should move or react, find out why it "
                        "doesn't: start with your own code (does its update loop run, does its clock advance, "
                        "is a key read at all), and test what you suspect by running it rather than reasoning "
                        "about it. Then send it again. If it's meant to be a still picture, just send it "
                        "again: it goes through the second time."}
    bad = [t for t in launch.get("targets") or [] if t["status"] == "failed"]
    return {"attached": False, "launch_check": "failed", "program": launch.get("program"),
            "error": f"{name} was not sent: the program in it doesn't start. "
                     + " ".join(f"On {t['target']} it {t['detail'] if not t['detail'].startswith('the ') else 'failed: ' + t['detail']}."
                                for t in bad),
            "output": {t["target"]: t["output"] for t in bad if t.get("output")},
            "next": "Agent HQ built it in a clean folder from what you sent and started it with no arguments "
                    "in a terminal (Windows programs under Wine). Fix the cause, then send it again. Passing "
                    "tests don't change this: the program itself has to start."}
