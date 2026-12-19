"""Does a README an agent sends match the files that come with it?

Seen 2026-12-19: a game arrived as a ready-built .exe with a README that explained how to
compile it, and none of the source. The launch check passed, since the .exe starts; nothing
had compared the README with what was sent.

Agent HQ does that just before the reply goes out, when every file is known. It is all code:
no model gives the verdict. For every README sent (loose or inside an archive) it looks for:

* build steps whose project file nobody sent (`cargo build` without a Cargo.toml);
* a file the reader is told to run or open that isn't there;
* a ready-built program that came along but that the README, full of build steps, never names.

A mismatch goes back to the agent once, with what doesn't match (nudge, called by the output
validator in app/runtime.py). What still doesn't match is marked on the file for the user
(mark, called when files are put on the message): Attachment.readme.

A README sent on its own is left alone: it's the thing asked for, about a project the user
has. "Sent" means anything in the conversation, so a corrected README, or one for the files
of an earlier reply or the user's own, is compared with those too. When an archive can't be
listed, nothing is said: guessing would send good work back.
"""

from __future__ import annotations

import io
import logging
import re
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from sqlmodel import select

from . import attachments as att
from . import db
from .models import Attachment

log = logging.getLogger("agent_hq.readme_check")

MAX_READMES = 10
MAX_README_BYTES = 512 * 1024
MAX_PROBLEMS = 6
_README = re.compile(r"^readme([-_.][\w-]+)?(\.(md|markdown|txt|rst))?$", re.I)
_VERSION = re.compile(r"-v\d+(?=(\.\w+)*$)", re.I)      # Agent HQ's own renaming: game-v2.exe
# Other people's files inside a project: their READMEs aren't about this delivery.
VENDORED = {"node_modules", ".venv", "venv", "vendor", "third_party", "site-packages", ".git", "target"}
BUILT_EXT = (".exe", ".msi", ".jar", ".apk", ".appimage", ".dmg", ".deb", ".rpm")
SCRIPT_EXT = (".py", ".js", ".mjs", ".ts", ".sh", ".bat", ".cmd", ".ps1", ".html", ".rb", ".php", ".lua")
# Folders builds write to: a path through one is a build's result, not a file that was sent.
BUILD_DIRS = {"target", "dist", "build", "out", "bin", "release", "debug", "obj", ".venv", "venv", "node_modules"}
# Programs of the system, named in commands like any other.
SYSTEM = {"powershell.exe", "pwsh.exe", "cmd.exe", "wsl.exe", "explorer.exe", "python.exe", "py.exe", "node.exe",
          "rustup-init.exe", "cargo.exe", "go.exe", "git.exe", "winget.exe", "msiexec.exe", "java.exe", "npm.cmd"}
# Build steps, and the files any one of which makes them possible.
BUILDS: list[tuple[re.Pattern, tuple[str, ...], str]] = [
    (re.compile(r"cargo\s+(?:\+\S+\s+)?(?:build|run|test|check|bench|clippy|install\s+--path)\b"), ("cargo.toml",),
     "Cargo.toml"),
    (re.compile(r"go\s+(?:build|run|test|generate|mod\s+(?:tidy|download))\b(?!.*@)"), ("go.mod", "*.go"), "go.mod"),
    (re.compile(r"(?:npm\s+(?:ci|run|start|test)|npm\s+(?:install|i)\s*$|(?:yarn|pnpm|bun)(?:\s+(?:install|run|start|build|dev))?\s*$"
                r"|(?:yarn|pnpm|bun)\s+run\b)"), ("package.json",), "package.json"),
    (re.compile(r"(?:python3?\s+-m\s+|py\s+-m\s+)?pip3?\s+install\s+(?:-e\s+)?\.(?:\[|\s|$)"),
     ("pyproject.toml", "setup.py", "setup.cfg"), "pyproject.toml"),
    (re.compile(r"(?:poetry\s+install|uv\s+sync)\b"), ("pyproject.toml",), "pyproject.toml"),
    (re.compile(r"make(?:\s+[\w-]+)*\s*$"), ("makefile", "gnumakefile"), "Makefile"),
    (re.compile(r"cmake\s+(?!--version)"), ("cmakelists.txt",), "CMakeLists.txt"),
    (re.compile(r"dotnet\s+(?:build|run|publish|restore|test)\b"), ("*.csproj", "*.fsproj", "*.vbproj", "*.sln", "*.slnx"),
     "the .csproj or .sln file"),
    (re.compile(r"(?:mvn|\./mvnw)\s"), ("pom.xml",), "pom.xml"),
    (re.compile(r"(?:gradle|(?:\./|\.\\)gradlew(?:\.bat)?)\s"), ("build.gradle", "build.gradle.kts"), "build.gradle"),
    (re.compile(r"docker\s+build\b"), ("dockerfile", "*.dockerfile"), "the Dockerfile"),
    (re.compile(r"docker(?:\s+|-)compose\b.*\b(?:up|build)\b"),
     ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml"), "the compose file"),
]
_PROJECT_FILES = {n for _, names, _ in BUILDS for n in names}
_FENCE = re.compile(r"^[ \t]*(```+|~~~+)[^\n]*\n(.*?)^[ \t]*\1[ \t]*$", re.M | re.S)
_SPAN = re.compile(r"`([^`\n]+)`")
_PROMPT = re.compile(r"^\s*(?:\$|>|#|PS[^>]*>|[A-Z]:\\[^>]*>)\s+")
_ENV = re.compile(r"^(?:sudo\s+|[A-Z_][A-Z0-9_]*=\S*\s+)+")
# A heading that promises build steps, for a README that describes them without commands.
_BUILD_HEADING = re.compile(r"^#{1,6}\s+.*\b(?:from source|compil(?:e|ing|ation)|build(?:ing)?(?:\s+(?:instructions|steps|it|the\s+\w+))"
                            r"|how to build)\b.*$", re.I | re.M)
_FILE = r"[\w.~$%<>{}\-]+(?:[/\\][\w.~$%<>{}\-]+)*"
_INTERPRETER = re.compile(rf"^(?:python3?|py(?:\s+-3)?|node|bash|sh|ruby|php|lua|deno\s+run|java\s+-jar|"
                          rf"(?:powershell|pwsh)(?:\.exe)?(?:\s+-ExecutionPolicy\s+\w+)?\s+-File)\s+({_FILE}\.\w+)(?=\s|$)", re.I)
_DIRECT = re.compile(rf"^(?:\./|\.\\|start\s+)({_FILE})(?=\s|$)")
_BARE = re.compile(rf"^({_FILE}\.(?:exe|msi|bat|cmd|ps1|appimage))(?=\s|$)", re.I)
_REQUIREMENTS = re.compile(rf"\bpip3?\s+install\s+(?:\S+\s+)*?-r\s+({_FILE})")
# "Double-click pacman.exe", "run `start.bat`": only a verb right before the file counts.
_TOLD = re.compile(rf"\b(?:double[- ]click(?:ing)?(?:\s+on)?|run|launch|open|start|execute)\s+(?:the\s+(?:file\s+)?)?[`*\"']*"
                   rf"((?:\./|\.\\)?{_FILE}\.(?:exe|msi|bat|cmd|ps1|appimage|sh|py|jar|html))\b", re.I)
# Commands that make the file they name, or fetch the project from elsewhere.
_MAKES = re.compile(rf"(?:>\s*|\s-[oO]\s+|--output\s+)({_FILE})")
_COPIES = re.compile(rf"^(?:cp|copy|mv|move|ren|rename|Copy-Item|touch)\s+.*?({_FILE})\s*$", re.I)
_FETCHES = re.compile(r"^(?:curl|wget|Invoke-WebRequest|iwr)\b.*?([\w.\-]+)\s*$", re.I)
_CLONE = re.compile(r"\bgit\s+clone\s+(?:-\S+\s+(?:\d+\s+)?)*(\S+)")
_PLACEHOLDER = re.compile(r"[<>{}$%*]|\byour|user-?name|example|\brepo(?:sitory)?(?:[-_]?url)?(?:\.git)?$|path[/\\]to", re.I)


@dataclass
class Readme:
    att_id: str
    where: str            # README.md, or pacman.zip: pacman/README.md
    text: str


@dataclass
class Sent:
    """What the user has to go with a README."""

    names: set[str] = field(default_factory=set)      # base names, lower case, without -v2
    programs: list[str] = field(default_factory=list)  # ready-built programs this run sends
    shown: list[str] = field(default_factory=list)     # for the agent: what this run sends
    company: bool = False                              # an agent sent something besides READMEs


def _base(path: str) -> str:
    return _VERSION.sub("", path.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].lower())


def is_readme(path: str) -> bool:
    return bool(_README.match(_VERSION.sub("", PurePosixPath(path).name)))


# --------------------------------------------------------------------------- reading a README


def commands(text: str) -> list[str]:
    """The commands in a README: the lines of its code blocks, and its inline code."""
    lines: list[str] = []
    for m in _FENCE.finditer(text):
        lines += m.group(2).replace("\\\n", " ").splitlines()
    rest = _FENCE.sub("\n", text)
    lines += [ln.strip() for ln in rest.splitlines() if re.match(r"^(?: {4}|\t)\S", ln)]
    lines += _SPAN.findall(rest)
    out = []
    for line in lines:
        line = _PROMPT.sub("", line).strip()
        for part in re.split(r"\s*(?:&&|\|\||;)\s*", line):
            part = re.sub(r"\s+#\s.*$", "", _ENV.sub("", part)).strip()
            if part and not part.startswith(("#", "//")):
                out.append(part)
    return out


def _has(names: set[str], wanted: tuple[str, ...]) -> bool:
    return any(any(n.endswith(w[1:]) for n in names) if w.startswith("*") else w in names for w in wanted)


def problems(text: str, sent: Sent) -> list[str]:
    """What in a README doesn't match the files, each in a sentence. Empty: it matches."""
    cmds = commands(text)
    cloned = [m.group(1) for c in cmds if (m := _CLONE.search(c))]
    if any("://" in u or u.startswith("git@") for u in cloned if not _PLACEHOLDER.search(u)):
        return []  # it starts from a repository, not from the files sent
    found: list[str] = []
    building = False           # it has build steps
    for pattern, wanted, label in BUILDS:
        step = next((c for c in cmds if pattern.match(c)), None)
        if step is None:
            continue
        building = True
        if not _has(sent.names, wanted):
            found.append(f"it says to run `{step[:80]}`, but {label} wasn't sent")
    if not building and (m := _BUILD_HEADING.search(text)):
        building = True
        if not _has(sent.names, tuple(_PROJECT_FILES)):
            found.append(f"it has build instructions (\"{m.group(0).lstrip('# ').strip()[:80]}\"), but no project "
                         "to build was sent")

    made = {_base(m.group(1)) for c in cmds for p in (_MAKES, _COPIES, _FETCHES) if (m := p.search(c))}
    told = [m.group(1) for c in cmds for p in (_INTERPRETER, _DIRECT, _BARE, _REQUIREMENTS) if (m := p.search(c))]
    told += [m.group(1) for m in _TOLD.finditer(_FENCE.sub("\n", text))]
    missing: set[str] = set()
    for path in told:
        name = _base(path)
        folders = {x.lower() for x in re.split(r"[/\\]", path)[:-1]}
        if (name in sent.names or name in made or name in missing or name in SYSTEM or name in ("", ".", "..")
                or _PLACEHOLDER.search(path) or folders & BUILD_DIRS or f"{name}.exe" in sent.names):
            continue
        if building and not name.endswith(SCRIPT_EXT + (".txt",)):
            continue  # a build's result: the build steps are what's wrong, or right
        missing.add(name)
        found.append(f"it tells the reader to use {path}, which wasn't sent")

    if building and sent.programs:
        # A path through a build folder is where the reader's own build would put it.
        loose = re.sub(rf"(?:{_FILE}[/\\])?(?:target|dist|build|out|bin|release|debug)[/\\]{_FILE}", " ", text, flags=re.I)
        low = _VERSION.sub("", loose.lower())
        unnamed = [p for p in sent.programs if not re.search(rf"(?<![\w-]){re.escape(_base(p))}(?![\w-])", low)]
        if len(unnamed) == len(sent.programs):
            found.append(f"it explains how to build the program, but never says that the ready-built {unnamed[0]} "
                         "is included")
    return found[:MAX_PROBLEMS]


# --------------------------------------------------------------------------- what was sent


def _listing(name: str, data: bytes) -> tuple[list[str], dict[str, str]] | None:
    """(the files in an archive, its READMEs). None: it can't be listed."""
    files: list[str] = []
    readmes: dict[str, str] = {}

    def wanted(path: str, size: int) -> bool:
        folders = {x.lower() for x in path.split("/")[:-1]}
        return (is_readme(path) and size <= MAX_README_BYTES and len(readmes) < MAX_READMES
                and not folders & VENDORED)
    try:
        if name.lower().endswith(".zip"):
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                for i in z.infolist():
                    if not i.is_dir():
                        files.append(i.filename)
                        if wanted(i.filename, i.file_size):
                            readmes[i.filename] = z.read(i).decode("utf-8", "replace")
        elif ".tar" in name.lower() or name.lower().endswith(".tgz"):
            with tarfile.open(fileobj=io.BytesIO(data)) as t:
                for i in t:
                    if i.isfile():
                        files.append(i.name)
                        if wanted(i.name, i.size) and (f := t.extractfile(i)) is not None:
                            readmes[i.name] = f.read().decode("utf-8", "replace")
        else:
            return None
    except Exception:  # damaged, encrypted, or a compression Python doesn't read
        return None
    return files, readmes


def look(thread_id: str, job_id: str | None) -> tuple[list[Readme], Sent] | None:
    """This run's READMEs and everything the user has to go with them. None: nothing to check."""
    if not job_id:
        return None
    with db.session() as s:
        rows = s.exec(select(Attachment.id, Attachment.name, Attachment.source, Attachment.job_id, Attachment.message_id)
                      .where(Attachment.thread_id == thread_id).order_by(Attachment.created_at)).all()
    mine = {r.id for r in rows if r.job_id == job_id and r.message_id is None}
    if not any(r.id in mine and (is_readme(r.name) or att._stem(r.name)[1]) for r in rows):
        return None
    readmes: list[Readme] = []
    sent = Sent()
    for r in rows:
        files, inside = [r.name], {}
        archive = att._stem(r.name)[1]
        if archive or (r.id in mine and is_readme(r.name)):
            a = att.get(r.id)
            if a is None:
                continue
            if archive:
                listed = _listing(a.name, a.data)
                if listed is None:
                    return None
                files, inside = listed
                inside = {f"{a.name}: {p}": text for p, text in inside.items()}
            elif a.size <= MAX_README_BYTES:
                inside = {a.name: a.data.decode("utf-8", "replace")}
        sent.names |= {_base(f) for f in files}
        if r.source != "user" and any(not is_readme(f) for f in files):
            sent.company = True
        if r.id in mine:
            readmes += [Readme(r.id, where, text) for where, text in inside.items()]
            sent.programs += [PurePosixPath(f).name for f in files if f.lower().endswith(BUILT_EXT)
                              and not {x.lower() for x in f.split("/")[:-1]} & VENDORED]
            sent.shown.append(r.name + (f" ({', '.join(files[:20])}{', ...' if len(files) > 20 else ''})" if archive else ""))
    if not readmes or not sent.company:
        return None
    return readmes[:MAX_READMES], sent


def check(thread_id: str, job_id: str | None) -> tuple[dict[str, list[str]], dict[str, list[str]], Sent] | None:
    """(problems by README, problems by attachment ID, what was sent), or None when there's
    nothing to check. Never raises: a check that can't run mustn't cost you the reply."""
    try:
        found = look(thread_id, job_id)
        if found is None:
            return None
        readmes, sent = found
        by_name: dict[str, list[str]] = {}
        by_att: dict[str, list[str]] = {}
        for r in readmes:
            if bad := problems(r.text, sent):
                by_name[r.where] = bad
                by_att.setdefault(r.att_id, []).extend(bad)
        return by_name, by_att, sent
    except Exception:
        log.exception("couldn't compare the README of job %s with its files", job_id)
        return None


# --------------------------------------------------------------------------- what comes of it


def nudge(thread_id: str, job_id: str | None) -> str | None:
    """What the agent is told when a README it's about to hand over doesn't match."""
    found = check(thread_id, job_id)
    if not found or not found[0]:
        return None
    lines = [f"- {where}: " + "; ".join(bad) + "." for where, bad in found[0].items()]
    return ("The README doesn't match the files you're sending with it:\n" + "\n".join(lines)
            + "\nThis run sends: " + "; ".join(found[2].shown) + ".\nThe README is for someone who has only the files in "
              "this conversation. Either rewrite it for them (how to run what they got, with no steps they can't "
              "follow), or send the files it needs, whichever fits what the user asked for. Send a corrected README "
              "the way you sent it before, with the same path and name, so it replaces this one; when it's in an "
              "archive, pack and send the archive again.")


def mark(thread_id: str, job_id: str | None) -> None:
    """Write what doesn't match on the files about to be shown: {"problems": [...]}."""
    found = check(thread_id, job_id)
    if not found or not found[1]:
        return
    with db.session() as s:
        for att_id, bad in found[1].items():
            if (row := s.get(Attachment, att_id)) is not None:
                row.readme = {"problems": list(dict.fromkeys(bad))[:MAX_PROBLEMS]}
                s.add(row)
        s.commit()
