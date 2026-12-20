"""Launch check: does a program an agent is about to send actually start?

Agent HQ calls it (the hidden ahq_launch_check tool) for agents whose Launch check setting is
on, when they send a file with send_from_workbench. Nothing here asks a model: the project is
copied to a clean folder, built, and started with no arguments in a real terminal. Still
running after a few seconds, or finished with exit code 0, passes.

Why, seen 2026-12-16: a Go game came with 34 passing self-tests that never opened a terminal,
and died at once on Windows with "invalid console handle". On Linux it ran fine, because the
broken file was only compiled for Windows. So a Go project with Windows code is also built
for Windows and started under Wine.

What is checked is what is sent: an archive is unpacked and started from there, so a file
missing from it shows. Go, Rust and Python projects and built programs (.exe, Linux binaries)
are checked; anything else comes back as "none", and what can't be started here as "unchecked".

Rust projects are always built and started on both Linux and Windows, unless their Cargo.toml
names the one system they're for (see rust_systems).

A program with a window gets a virtual screen, and the screen is watched: once the picture
settles, a few keys are pressed, and when nothing changes the result is "still". Seen
2026-12-16: a game whose clock never ran opened its window and stayed one frozen picture, and
"started and kept running" passed it.

It proves that a program starts and reacts, not that it works.
"""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import platform
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import tarfile
import termios
import threading
import time
import uuid
import zipfile
import zlib
from pathlib import Path

from terminal import raw_mode, reads_keys, untried

SECONDS = float(os.environ.get("WORKBENCH_LAUNCH_SECONDS", "8"))
BUILD_TIMEOUT = 300
RUST_BUILD_TIMEOUT = 600   # per system; the first build compiles every crate
RUST_CACHE_MAX = 5 * 1024 ** 3  # bytes of compiled crates kept between checks
WINE_SETUP_TIMEOUT = 180
MAX_UNPACKED = 500 * 1024 * 1024
MAX_ENTRIES = 20_000
MAX_BUILT = 3           # built programs started from one archive
MAX_PROGRAMS = 3        # programs of one project started when none is clearly the main one
TAIL = 1500             # characters of output kept
ARCHIVES = (".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")
SKIP = {".git", "node_modules", ".venv", "venv", "__pycache__", "target", ".pytest_cache", ".cache"}
LINUX, WINDOWS = "Linux", "Windows"
# The virtual screen of a program with a window (see Screen). In seconds:
WINDOW_WAIT = 15.0      # for a window to open
SETTLED = 2.0           # without a change, the picture has settled; then keys are pressed
MOVING = 6.0            # changing all along for this long: it moves by itself
MOVING_CHANGES = 12     # what "all along" is; a slow start paints a few times, a game all the time
SCREEN_MAX = 60.0       # all of it, program start included
# What gets pressed: starts and plays most games, and moves the focus in a form. Nothing that
# commonly closes a program (no Escape, no Q).
KEYS = ("Return", "space", "Left", "Right", "Up", "Down", "Tab", "a", "d")

_PROXIES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_=>])")
_USAGE = re.compile(r"^\s*usage\b", re.I | re.M)
_MAIN_GUARD = re.compile(r"^if\s+__name__\s*==\s*['\"]__main__['\"]", re.M)
_GUI = re.compile(r"^\s*(?:import|from)\s+(?:tkinter|pygame|PyQt[56]|PySide[26]|pyglet|wx|kivy)\b", re.M)
# Go libraries that open a window, so the program needs a display to start.
_GO_GUI = re.compile(r"""^\s*(?:import\s+)?(?:[\w.]+\s+)?"(?:github\.com/(?:hajimehoshi/ebiten|go-gl/glfw|veandco/go-sdl2"""
                     r"""|gen2brain/raylib-go|gopxl/pixel|faiface/pixel|wailsapp/wails|AllenDang/giu|lxn/walk)"""
                     r"""|fyne\.io/fyne|gioui\.org/app)""", re.M)
# Crates that open a window, by the name they have in Cargo.toml.
_RUST_GUI = {"macroquad", "miniquad", "bevy", "winit", "eframe", "egui_glow", "iced", "ggez", "sdl2", "sdl3", "minifb",
             "pixels", "glutin", "glium", "glfw", "raylib", "slint", "druid", "gtk", "gtk4", "fltk", "tauri", "wry",
             "tao", "piston", "piston_window", "speedy2d", "notan", "nannou", "tetra", "show-image", "kiss3d",
             "three-d", "fyrox", "floem", "gpui", "vizia", "xilem", "freya", "native-windows-gui", "softbuffer"}
RUST_WINDOWS = "x86_64-pc-windows-gnu"
# What the workbench lacks, not the program: such a build or start is unchecked, never failed.
_RUST_CANT_BUILD = re.compile(
    r"^.*(?:system library `[^`]+` required by|pkg-config has not been configured to support cross|could not run "
    r"`?\"?[^\n]*pkg-config|cannot find -l|unable to find library -l|Could not find directory of OpenSSL|Unable to find "
    r"libclang|failed to find tool|is `[\w.+-]+` not installed|requires rustc \d|may not be used on the stable release"
    r"|failed to download|download of [^\n]* failed|Could(?:n't| not) resolve host|CONNECT tunnel failed|Unable to update "
    r"https?://).*$", re.I | re.M)
_RUST_CANT_START = re.compile(
    r"^.*(?:no suitable (?:graphics )?adapter|NoSuitableAdapter|RequestAdapterError|Unable to find a GPU|failed to find an "
    r"appropriate adapter|ERROR_INCOMPATIBLE_DRIVER|NoAvailablePixelFormat|cannot open shared object file|NoDevice\b|DeviceNotAvailable|no (?:default )?"
    r"(?:audio |output )+device).*$", re.I | re.M)
_WINDOWS_MODULES = r"(?:msvcrt|winreg|winsound|_winapi|win32\w*|pywintypes)"
_NO_WINDOWS_MODULE = re.compile(rf"No module named '{_WINDOWS_MODULES}")
_WINDOWS_PY = re.compile(rf"^\s*(?:import|from)\s+{_WINDOWS_MODULES}\b|\bctypes\.(?:windll|WinDLL)\b", re.M)
_NEWER_GO = re.compile(r"requires go >=|go\.mod requires go")

_cache: dict[str, dict] = {}
_lock = asyncio.Lock()


ORDER = ("failed", "still", "unchecked", "passed")  # worst first


def one(target: str, status: str, detail: str, output: str = "") -> dict:
    return {"target": target, "status": status, "detail": detail, "output": output}


def verdict(program: str, targets: list[dict]) -> dict:
    """The targets together. Passed only when every one did: a system that couldn't be
    checked is never hidden behind one that could."""
    states = {t["status"] for t in targets}
    status = next((x for x in ORDER if x in states), "none")
    return {"status": status, "program": program, "targets": targets}


# --------------------------------------------------------------------------- running


def clean(raw: bytes) -> str:
    text = _ANSI.sub("", raw.decode(errors="replace")).replace("\r", "")
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()[-TAIL:]


class Screen:
    """A virtual screen for one program, and what happened on it. Its picture is a file
    (Xvfb's -fbdir), so looking at it needs no tool and doesn't disturb the program."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.display = ""
        self.seen = ""                   # moves | reacts | still | nothing ("": didn't get that far)
        self.done = threading.Event()    # nothing more to find out: the program can be ended

    def __enter__(self) -> Screen:
        self.folder.mkdir(parents=True, exist_ok=True)
        r, w = os.pipe()
        try:
            self.proc = subprocess.Popen(
                ["Xvfb", "-displayfd", str(w), "-screen", "0", "1280x1024x24", "-fbdir", str(self.folder),
                 # -noreset: or the server starts over each time its last client leaves, which
                 # xdotool does all the time, and a program connecting just then can't
                 "-nolisten", "tcp", "-noreset"], pass_fds=(w,), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True)
            os.close(w)
            w = -1
            # The whole line: the server writes the number and the newline apart, and gives up
            # when the second can't be written because nobody reads any more.
            said = b""
            while not said.endswith(b"\n") and select.select([r], [], [], 20)[0]:
                got = os.read(r, 16)
                if not got:
                    break
                said += got
            if said.endswith(b"\n"):
                self.display = ":" + said.decode().strip()
        finally:
            os.close(r)
            if w >= 0:
                os.close(w)
        return self

    def __exit__(self, *exc) -> None:
        self.done.set()
        try:
            os.killpg(self.proc.pid, signal.SIGTERM)  # so it removes its lock file
            self.proc.wait(timeout=5)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            self.proc.kill()
            self.proc.wait()

    def up(self) -> bool:
        return bool(self.display) and self.proc.poll() is None

    def picture(self) -> int:
        """A fingerprint of what's on the screen."""
        data = (self.folder / "Xvfb_screen0").read_bytes()
        return zlib.crc32(memoryview(data)[int.from_bytes(data[:4], "big"):])  # after the XWD header

    def xdotool(self, *args: str) -> str:
        try:
            return subprocess.run(["xdotool", *args], env={**os.environ, "DISPLAY": self.display}, timeout=5,
                                  capture_output=True, text=True).stdout
        except (OSError, subprocess.TimeoutExpired):
            return ""

    def windows(self) -> list[str]:
        """The windows showing on it. By class as well as name: many have no title."""
        return self.xdotool("search", "--onlyvisible", ".").split()

    def focus(self) -> None:
        """Point at the program's window and give it the keyboard: there's no window manager to."""
        for win in self.windows()[-3:]:
            self.xdotool("mousemove", "--window", win, "40", "40")
            self.xdotool("windowfocus", win)

    def watch(self) -> None:
        try:
            self.seen = self._watch()
        except OSError:
            pass  # the picture can't be read: say nothing about it
        self.done.set()

    def _watch(self) -> str:
        end = time.monotonic() + WINDOW_WAIT
        # Not until there's a window: Wine takes a while to open one, and its opening would
        # look like a reaction to the keys.
        while not self.windows():
            if time.monotonic() > end:
                return "nothing"
            if self.done.wait(0.25):
                return ""
        self.focus()
        begun = changed = time.monotonic()
        changes = 0
        last = self.picture()
        while time.monotonic() - changed < SETTLED:
            if self.done.wait(0.2):
                return ""
            now = self.picture()
            if now != last:
                last, changed, changes = now, time.monotonic(), changes + 1
                if changed - begun > MOVING * (1 if changes >= MOVING_CHANGES else 2):
                    return "moves"
        # One change isn't a reaction: a window can finish painting late, whatever was pressed.
        # It has to happen again.
        self.focus()
        hits = 0
        while True:
            before = hits
            for key in (*KEYS, ""):
                if key:
                    self.xdotool("keydown", key)
                if self.done.wait(0.2 if key else 1):
                    return ""
                if key:
                    self.xdotool("keyup", key)
                if self.picture() != last:
                    hits += 1
                    calm = self._calm()
                    if hits > 1 or calm is None:
                        return "reacts"
                    last = calm
            if hits == before:
                return "still"

    def _calm(self) -> int | None:
        """The picture once it stops changing, or None when it goes on for a few seconds."""
        last, same = self.picture(), 0
        for _ in range(15):
            self.done.wait(0.2)
            now = self.picture()
            same = same + 1 if now == last else 0
            last = now
            if same >= 3:
                return last
        return None


def launch(argv: list[str], cwd: Path, env: dict[str, str], seconds: float,
           done: threading.Event | None = None, saw: dict | None = None) -> tuple[int | None, bytes]:
    """Start a program in its own terminal, 100 by 30, and watch it: (exit code, or None when
    it was still running; the last of its output). Nothing is typed into it. `done`: stop
    watching when it's set. `saw["keys"]`: it put the terminal in the mode for single keys."""
    master, slave = pty.openpty()
    try:
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        try:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave,
                                    start_new_session=True,
                                    # its controlling terminal, so /dev/tty opens too
                                    preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        finally:
            os.close(slave)
        out = b""
        end = time.monotonic() + seconds
        rc: int | None = None
        try:
            while True:
                rc = proc.poll()
                if saw is not None and rc is None and raw_mode(master):
                    saw["keys"] = True
                left = end - time.monotonic()
                # Once it has exited, only take what's already there: a child it left behind
                # may hold the terminal open.
                ready, _, _ = select.select([master], [], [], 0.1 if rc is None else 0)
                if ready:
                    try:
                        out = (out + os.read(master, 65536))[-65536:]
                    except OSError:  # every end of the terminal is closed
                        if rc is None:
                            try:
                                rc = proc.wait(timeout=max(0.1, left))
                            except subprocess.TimeoutExpired:
                                pass
                        break
                elif rc is not None:
                    break
                if left <= 0 or (done is not None and done.is_set() and rc is None):
                    break
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        return rc, out
    finally:
        os.close(master)


def judge(target: str, rc: int | None, raw: bytes, seen: str = "") -> dict:
    out = clean(raw)
    if target == WINDOWS and "wine: Unhandled" in out:
        return one(target, "failed", "crashed", out)
    if rc is None and seen == "still":
        return one(target, "still", "started, but nothing on its screen moves, and pressing keys changes nothing", out)
    if rc is None and seen == "nothing":
        return one(target, "still", "started, but opened no window", out)
    if rc is None:
        return one(target, "passed", {"moves": "started, and its screen moves",
                                      "reacts": "started, and reacts to keys"}.get(seen, "started and kept running"))
    if rc == 0:
        return one(target, "passed", "ran and finished")
    if rc in (1, 2, 64) and _USAGE.search(out):
        return one(target, "passed", "started, and asked for arguments")
    if _NO_WINDOWS_MODULE.search(out):
        return one(target, "unchecked", "it needs Windows, and Python programs can only be started on Linux here", out)
    if rc < 0:
        try:
            how = signal.Signals(-rc).name
        except ValueError:
            how = f"signal {-rc}"
        return one(target, "failed", f"crashed ({how})", out)
    return one(target, "failed", f"stopped with exit code {rc}", out)


def build(argv: list[str], cwd: Path, env: dict[str, str]) -> tuple[bool, str]:
    proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = proc.communicate(timeout=BUILD_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        return False, f"the build took longer than {BUILD_TIMEOUT} seconds\n{clean(out)}"
    return proc.returncode == 0, clean(out)


class Bench:
    """Where and with what programs are started."""

    def __init__(self, env: dict[str, str], python: Path, cache: Path, seconds: float, scratch: Path) -> None:
        self.scratch = scratch
        self.build_env = dict(env)
        # The program itself gets no way out: the proxy is for downloading what it needs.
        self.env = {k: v for k, v in env.items() if k not in _PROXIES} | {"TERM": "xterm-256color"}
        self.python = python
        self.cache = cache
        self.wine_home = cache / "wine"
        self.seconds = seconds

    def run(self, target: str, argv: list[str], cwd: Path, env: dict[str, str], seconds: float, gui: bool) -> dict:
        """Start it, on a virtual screen that's watched when it has a window, and judge it."""
        if not gui or not shutil.which("Xvfb") or not shutil.which("xdotool"):
            saw: dict = {}
            found = judge(target, *launch(argv, cwd, env, seconds, saw=saw))
            # Not under Wine: it puts the terminal in that mode for any console program.
            return found | {"keys": True} if saw.get("keys") and target == LINUX else found
        no_screen = one(target, "unchecked", "it has a window, and the virtual screen for it didn't work")
        with Screen(self.scratch / f"screen-{uuid.uuid4().hex[:6]}") as screen:
            if not screen.up():
                return no_screen
            watcher = threading.Thread(target=screen.watch, daemon=True)
            watcher.start()
            rc, out = launch(argv, cwd, env | {"DISPLAY": screen.display}, SCREEN_MAX, screen.done)
            screen.done.set()
            watcher.join(timeout=10)
            if not screen.up():  # whatever the program did then isn't its fault
                return no_screen
            return judge(target, rc, out, screen.seen)

    def linux(self, argv: list[str], cwd: Path, gui: bool = False) -> dict:
        return self.run(LINUX, argv, cwd, self.env, self.seconds, gui)

    def wine_env(self) -> dict[str, str]:
        keep = {k: v for k, v in self.env.items() if not k.startswith("MALLOC_")}  # upsets Wine
        return keep | {"WINEPREFIX": str(self.wine_home), "WINEDEBUG": "-all", "WINEARCH": "win64",
                       # no Mono or Gecko downloads, menu entries or crash dialogs
                       "WINEDLLOVERRIDES": "mscoree,mshtml=;winemenubuilder.exe=d;winedbg.exe=d"}

    def wine_ready(self) -> str:
        """Set up Wine's folder the first time (about a minute). Returns why it can't run, or ""."""
        if not shutil.which("wine"):
            return "this workbench's image has no Wine"
        done = self.wine_home / ".ahq-ready"
        if done.exists():
            return ""
        shutil.rmtree(self.wine_home, ignore_errors=True)
        self.wine_home.mkdir(parents=True)
        try:
            subprocess.run(["wineboot", "-i"], env=self.wine_env(), timeout=WINE_SETUP_TIMEOUT,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return "Wine took too long to set up"
        finally:
            self.wine_stop()
        if not (self.wine_home / "drive_c" / "windows" / "system32" / "kernel32.dll").exists():
            return "Wine couldn't be set up"
        done.touch()
        return ""

    def wine_stop(self) -> None:
        try:
            subprocess.run(["wineserver", "-k"], env=self.wine_env(), timeout=20, stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def windows(self, exe: Path, cwd: Path, gui: bool = False) -> dict:
        if why := self.wine_ready():
            return one(WINDOWS, "unchecked", why)
        try:
            return self.run(WINDOWS, ["wine", str(exe)], cwd, self.wine_env(), self.seconds + 4,
                            gui or windows_gui(exe))
        finally:
            self.wine_stop()


# --------------------------------------------------------------------------- what it is


def magic(p: Path) -> str:
    """"exe" (Windows), "elf" (Linux) or ""."""
    try:
        with p.open("rb") as f:
            head = f.read(64)
            if head[:4] == b"\x7fELF":
                f.seek(16)
                kind = int.from_bytes(f.read(2), "little")
                return "elf" if kind in (2, 3) and ".so" not in p.name else ""
            if head[:2] == b"MZ" and p.suffix.lower() == ".exe":
                return "exe"
    except OSError:
        pass
    return ""


def windows_gui(exe: Path) -> bool:
    """A Windows program with windows of its own rather than a console one (PE subsystem 2)."""
    try:
        data = exe.open("rb").read(4096)
        pe = int.from_bytes(data[0x3C:0x40], "little")
        return int.from_bytes(data[pe + 24 + 68:pe + 24 + 70], "little") == 2
    except (OSError, IndexError):
        return False


def text(p: Path) -> str:
    try:
        return p.read_text(errors="replace")
    except OSError:
        return ""


def go_wants_windows(files: list[Path]) -> bool:
    """Whether a Go project has code of its own for Windows."""
    for f in files:
        if f.name.endswith("_test.go"):
            continue
        if re.search(r"_windows(_[a-z0-9]+)?\.go$", f.name):
            return True
        src = text(f)
        if any(re.search(r"(?<!!)\bwindows\b", line) for line in re.findall(r"^//go:build (.*)$", src, re.M)):
            return True
        if "runtime.GOOS" in src and '"windows"' in src:
            return True
    return False


def tree(root: Path, pattern: str) -> list[Path]:
    return sorted((p for p in root.rglob(pattern) if p.is_file() and not SKIP & set(p.relative_to(root).parts)),
                  key=lambda p: (len(p.relative_to(root).parts), str(p)))


def fingerprint(root: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            h.update(str(p.relative_to(root)).encode() + b"\0")
            h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


# --------------------------------------------------------------------------- the checks


def together(target: str, runs: list[tuple[str, dict]]) -> dict:
    """Several programs on one system as one result: the worst, naming the program."""
    if len(runs) == 1:
        return runs[0][1]
    name, worst = min(runs, key=lambda r: ORDER.index(r[1]["status"]))
    if worst["status"] == "passed":
        return one(target, "passed", "started: " + ", ".join(n for n, _ in runs))
    return one(target, worst["status"], f"{name}: {worst['detail']}", worst["output"])


def go_programs(root: Path, mains: list[Path]) -> list[Path]:
    """Which of a Go project's programs to start: the one at its top or named like the project
    (cmd/galaga of module galaga), since the others are helpers; else all of them.

    Seen 2026-12-16: a game came with cmd/galaga and a render check, cmd/paintest, and with
    two programs the check started neither."""
    if len(mains) < 2 or root in mains:
        return [root] if root in mains else mains
    m = re.search(r"^module\s+(\S+)", text(root / "go.mod"), re.M)
    parts = [x for x in (m.group(1) if m else "").strip('"').split("/") if not re.fullmatch(r"v\d+", x)]
    named = [d for d in mains if parts and d.name.lower() == parts[-1].lower()]
    return named or mains


def check_go(root: Path, bench: Bench, scratch: Path) -> dict:
    files = tree(root, "*.go")
    gui = any(_GO_GUI.search(text(f)) for f in files)
    own_windows = go_wants_windows(files)
    targets: list[dict] = []
    names: list[str] = []
    module = (root / "go.mod").exists()
    for target, goos in ((LINUX, "linux"), (WINDOWS, "windows")):
        # A program with a window is one people run on their own computer, so it's started on
        # both. Anything else only where its code says it belongs.
        if target == WINDOWS and not (own_windows or gui):
            continue
        env = bench.build_env | {"GOOS": goos}
        if target == WINDOWS:
            env |= {"GOARCH": "amd64", "CGO_ENABLED": "0"}
        if module:
            ok, out = build(["go", "list", "-e", "-f", "{{if eq .Name \"main\"}}{{.Dir}}{{end}}", "./..."], root, env)
            mains = [Path(ln) for ln in out.splitlines() if ln.startswith(str(root))] if ok else []
            if not ok and _NEWER_GO.search(out):
                targets.append(one(target, "unchecked", "it asks for a newer Go than the workbench has", out))
                continue
            if not mains and ok and target == LINUX and own_windows:
                continue  # a Windows-only program
            if len(mains) != 1:  # the helpers have to build too
                ok, out = build(["go", "build", "-buildvcs=false", "./..."], root, env)
                if not ok:
                    targets.append(one(target, "failed", "doesn't build", out))
                    continue
            if not mains:
                targets.append(one(target, "unchecked", "it builds, but has no program to start"))
                continue
            todo = [(d.name if d != root else root.name, [str(d)]) for d in go_programs(root, mains)]
        else:
            todo = [(root.name, [f.name for f in files if f.parent == root and not f.name.endswith("_test.go")])]
        if len(todo) > MAX_PROGRAMS:
            targets.append(one(target, "unchecked", f"it builds, but has {len(todo)} programs and none is clearly the main one"))
            continue
        runs = []
        for n, (name, what) in enumerate(todo):
            exe = scratch / f"launch-{goos}-{n}{'.exe' if target == WINDOWS else ''}"
            ok, out = build(["go", "build", "-buildvcs=false", "-o", str(exe), *what], root, env)
            if not ok:
                runs.append((name, one(target, "failed", "doesn't build", out)))
            elif target == WINDOWS:
                runs.append((name, bench.windows(exe, root, gui)))
            else:
                runs.append((name, bench.linux([str(exe)], root, gui)))
        names += [n for n, _ in todo if n not in names]
        targets.append(together(target, runs))
    return verdict(", ".join(names) or "the Go project", targets)


def rust_host() -> str:
    return f"{'aarch64' if platform.machine() in ('aarch64', 'arm64') else 'x86_64'}-unknown-linux-gnu"


def cargo(args: list[str], root: Path, env: dict[str, str]) -> tuple[int | None, list[dict], str]:
    """Run cargo: (exit code, or None when it took too long; its JSON messages; the rest)."""
    proc = subprocess.Popen(["cargo", *args], cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=RUST_BUILD_TIMEOUT)
        rc: int | None = proc.returncode
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        rc = None
    said = []
    for line in out.decode(errors="replace").splitlines():
        try:
            msg = json.loads(line)
        except ValueError:  # a build script's own output, or half a line
            continue
        if isinstance(msg, dict):
            said.append(msg)
    return rc, said, _ANSI.sub("", err.decode(errors="replace")).strip()


def rust_systems(packages: list[dict]) -> tuple[str, ...]:
    """The systems a Rust project is for: both, unless its Cargo.toml names one.

        [package.metadata.launch-check]
        systems = ["linux"]

    The other one then shows as not checked, with that reason: it's never left out."""
    for p in packages:
        meta = p.get("metadata")
        wants = meta.get("launch-check") if isinstance(meta, dict) else None
        names = wants.get("systems") if isinstance(wants, dict) else None
        if isinstance(names, list):
            if found := tuple(t for t in (LINUX, WINDOWS) if t.lower() in [str(n).lower() for n in names]):
                return found
    return LINUX, WINDOWS


def rust_programs(built: list[dict], packages: list[dict], project: str) -> list[dict]:
    """Which of the programs cargo built to start: the project's default or the one named like
    it, else all of them."""
    if len(built) < 2:
        return built
    main = {p["default_run"] for p in packages if p.get("default_run")}
    if not main and len(packages) == 1:
        main = {packages[0]["name"]}
    main = main or {project}
    same = lambda n: n.lower().replace("-", "_")  # noqa: E731
    return [b for b in built if same(b["target"]["name"]) in {same(m) for m in main}] or built


def check_rust(root: Path, bench: Bench, project: str = "") -> dict:
    """Build and start a Rust project on Linux and on Windows.

    Seen 2026-12-17: a game in Rust was sent as "Not launch checked", and the agent took a Linux
    build for all that could be done. Windows builds use the GNU toolchain (MinGW) and run under
    Wine. They're debug builds: quicker, and they also catch an integer overflow."""
    cache = bench.cache / "launch-rust"
    env = bench.build_env | {
        # Compiled crates are kept between checks, so the second check takes seconds.
        "CARGO_TARGET_DIR": str(cache), "CARGO_INCREMENTAL": "0", "CARGO_PROFILE_DEV_DEBUG": "0",
        # A rust-toolchain file would have rustup download another one, which it can't here.
        "RUSTUP_TOOLCHAIN": "stable"}
    rc, said, out = cargo(["metadata", "--no-deps", "--format-version", "1"], root, env)
    if rc != 0 or not said:
        return verdict("the Rust project", [one(LINUX, "failed", "its Cargo.toml can't be read", out[-TAIL:])])
    packages = said[0]["packages"]
    gui = any(d["name"] in _RUST_GUI and d.get("kind") != "dev" for p in packages for d in p["dependencies"])
    systems = rust_systems(packages)
    targets: list[dict] = []
    names: list[str] = []
    try:
        for target, triple in ((LINUX, rust_host()), (WINDOWS, RUST_WINDOWS)):
            if target not in systems:
                targets.append(one(target, "unchecked", f"its Cargo.toml says it's only for {systems[0]}"))
                continue
            if target == WINDOWS and not shutil.which("x86_64-w64-mingw32-gcc"):
                targets.append(one(target, "unchecked", "this workbench's image can't build Rust for Windows"))
                continue
            rc, said, out = cargo(["build", "--quiet", "--target", triple, "--message-format",
                                   "json-render-diagnostics"], root, env)
            if rc != 0:
                targets.append(rust_unbuilt(target, rc, out))
                continue
            built = [m for m in said if m.get("reason") == "compiler-artifact" and m.get("executable")]
            todo = rust_programs(built, packages, project)
            if not todo:
                targets.append(one(target, "unchecked", "it builds, but has no program to start"))
                continue
            if len(todo) > MAX_PROGRAMS:
                targets.append(one(target, "unchecked",
                                   f"it builds, but has {len(todo)} programs and none is clearly the main one"))
                continue
            runs = []
            for m in todo:
                exe, name = Path(m["executable"]), m["target"]["name"]
                # As cargo run does: some libraries find the program's assets with it.
                bench.env["CARGO_MANIFEST_DIR"] = str(Path(m["manifest_path"]).parent)
                r = bench.windows(exe, root, gui) if target == WINDOWS else bench.linux([str(exe)], root, gui)
                if r["status"] == "failed" and (why := _RUST_CANT_START.search(r["output"])):
                    r = one(target, "unchecked", f"it needs something the workbench doesn't have: {why[0].strip()[:200]}",
                            r["output"])
                runs.append((name, r))
                names += [name] if name not in names else []
            targets.append(together(target, runs))
    finally:
        tidy_rust(cache, [p["name"] for p in packages], root, env)
    return verdict(", ".join(names) or "the Rust project", targets)


def rust_unbuilt(target: str, rc: int | None, out: str) -> dict:
    """A build that didn't work, as the program's fault or the workbench's."""
    if rc is None:
        return one(target, "unchecked", f"building it took longer than {RUST_BUILD_TIMEOUT // 60} minutes (what was "
                                        "compiled is kept, so sending it again gets further)")
    if why := _RUST_CANT_BUILD.search(out):
        return one(target, "unchecked", f"the workbench can't build it: {why[0].strip()[:200]}", out[-TAIL:])
    # From the first error on: warnings come before it, and what follows is often caused by it.
    first = re.search(r"^error", out, re.M)
    return one(target, "failed", "doesn't build", out[first.start():][:TAIL] if first else out[-TAIL:])


def tidy_rust(cache: Path, packages: list[str], root: Path, env: dict[str, str]) -> None:
    """Keep the compiled crates and drop the project's own programs: each check builds it in a
    new folder, so they would pile up."""
    if not cache.exists():
        return
    cargo(["clean", "--target", rust_host(), "--target", RUST_WINDOWS,
           *(a for p in packages for a in ("-p", p))], root, env)
    size = sum(p.lstat().st_size for p in cache.rglob("*") if p.is_file())
    if size > RUST_CACHE_MAX:
        shutil.rmtree(cache, ignore_errors=True)


def python_entry(root: Path, project: str = "") -> tuple[Path | None, str]:
    """The program to start in a Python project, or why there's no clear one."""
    tops = [p for p in sorted(root.glob("*.py"))
            if not p.name.startswith("test_") and p.name not in ("setup.py", "conftest.py")]
    for name in ("main.py", "__main__.py", "app.py"):
        if (root / name) in tops:
            return root / name, ""
    guarded = [p for p in tops if _MAIN_GUARD.search(text(p))]
    if len(guarded) == 1:
        return guarded[0], ""
    # game/game.py beside a helper or two: the one named like its project
    if named := [p for p in guarded if p.stem.lower() in (root.name.lower(), project.lower())]:
        return named[0], ""
    if len(guarded) > 1:
        return None, f"{len(guarded)} programs ({', '.join(p.name for p in guarded[:4])}): which one to start isn't clear"
    if len(tops) == 1:
        return tops[0], ""
    return None, "no program to start was found (a main.py, say)"


def check_python(entry: Path, root: Path, bench: Bench) -> dict:
    sources = [text(p) for p in tree(root, "*.py")[:400]]
    targets = [bench.linux([str(bench.python), str(entry)], root, gui=any(_GUI.search(s) for s in sources))]
    if targets[0]["status"] != "unchecked" and any(_WINDOWS_PY.search(s) for s in sources):
        targets.append(one(WINDOWS, "unchecked", "it has code for Windows, which can't be started here for Python"))
    return verdict(str(entry.relative_to(root)), targets)


def check_built(files: list[Path], bench: Bench) -> dict:
    targets = []
    for f in files[:MAX_BUILT]:
        if magic(f) == "exe":
            targets.append(bench.windows(f, f.parent))
        else:
            f.chmod(0o755)
            targets.append(bench.linux([str(f)], f.parent))
    return verdict(", ".join(f.name for f in files[:MAX_BUILT]), targets)


def unpack(src: Path, dest: Path) -> str:
    """Unpack an archive into dest. Returns why it can't be, or ""."""
    try:
        if src.name.lower().endswith(".zip"):
            with zipfile.ZipFile(src) as z:
                infos = z.infolist()
                if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_UNPACKED:
                    return "the archive is too big to check"
                z.extractall(dest)
        else:
            with tarfile.open(src) as t:
                members = t.getmembers()
                if len(members) > MAX_ENTRIES or sum(m.size for m in members) > MAX_UNPACKED:
                    return "the archive is too big to check"
                t.extractall(dest, filter="data")
    except (zipfile.BadZipFile, tarfile.TarError, OSError, RuntimeError, EOFError) as e:
        return f"the archive can't be opened: {e}"
    return ""


def check_folder(root: Path, bench: Bench, scratch: Path, project: str = "") -> dict:
    """Everything in an unpacked archive that can be started."""
    found: list[dict] = []
    built = [p for p in tree(root, "*") if magic(p)]
    if built:
        found.append(check_built(built, bench))
    mods = tree(root, "go.mod")
    gos = [p for p in tree(root, "*.go") if not p.name.endswith("_test.go")]
    pys = tree(root, "*.py")
    if mods:
        found.append(check_go(mods[0].parent, bench, scratch))
    elif gos and any(re.search(r"^package main\b", text(p), re.M) for p in gos):
        found.append(check_go(gos[0].parent, bench, scratch))
    crates = tree(root, "Cargo.toml")
    if crates:
        found.append(check_rust(crates[0].parent, bench, project))
    if pys and not built and not found:
        top = pys[0].parent
        entry, why = python_entry(top, project)
        found.append(check_python(entry, top, bench) if entry
                     else verdict("the Python files", [one(LINUX, "unchecked", why)]))
    return verdict(", ".join(f["program"] for f in found), [t for f in found for t in f["targets"]])


def project_of(file: Path, workspace: Path) -> Path:
    """The Go project a file is in: the nearest folder up with a go.mod, else its own."""
    for d in (file.parent, *file.parent.parents):
        if (d / "go.mod").exists():
            return d
        if d == workspace:
            break
    return file.parent


def crate_of(file: Path, workspace: Path) -> Path | None:
    """The Rust project a file is in: the furthest folder up with a Cargo.toml, since a crate of
    a Cargo workspace doesn't build without the rest of it. None: it isn't in one."""
    found = None
    for d in (file.parent, *file.parent.parents):
        if (d / "Cargo.toml").exists():
            found = d
        if d == workspace:
            break
    return found


def copy_tree(src: Path, dest: Path) -> str:
    total = count = 0
    for base, dirs, names in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP]
        for n in names:
            p = Path(base) / n
            if p.is_symlink() or not p.is_file():
                continue
            total, count = total + p.stat().st_size, count + 1
            if total > MAX_UNPACKED or count > MAX_ENTRIES:
                return "its folder is too big to check"
            to = dest / p.relative_to(src)
            to.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, to)
    return ""


def _check(path: Path, workspace: Path, scratch: Path, bench: Bench) -> dict:
    none = {"status": "none", "program": "", "targets": []}
    low = path.name.lower()
    copy = scratch / "p"
    copy.mkdir(parents=True)
    if low.endswith(ARCHIVES):
        if why := unpack(path, copy):
            return verdict(path.name, [one(LINUX, "failed" if "opened" in why else "unchecked", why)])
        run = lambda: check_folder(copy, bench, scratch, re.split(r"[-_.]?v?\d*\.", low)[0])  # noqa: E731
        what = "archive"
    elif low.endswith(".go"):
        if low.endswith("_test.go"):
            return none
        if why := copy_tree(project_of(path, workspace), copy):
            return verdict(path.name, [one(LINUX, "unchecked", why)])
        run = lambda: check_go(copy, bench, scratch)  # noqa: E731
        what = "go"
    elif low.endswith(".rs"):
        if not (crate := crate_of(path, workspace)):
            return none
        if why := copy_tree(crate, copy):
            return verdict(path.name, [one(LINUX, "unchecked", why)])
        run = lambda: check_rust(copy, bench, crate.name)  # noqa: E731
        what = "rust"
    elif low.endswith(".py"):
        alone = len(list(path.parent.glob("*.py"))) == 1
        if low.startswith("test_") or not (alone or _MAIN_GUARD.search(text(path))):
            return none  # a module: the program that uses it is checked when it's sent
        if why := copy_tree(path.parent, copy):
            return verdict(path.name, [one(LINUX, "unchecked", why)])
        run = lambda: check_python(copy / path.name, copy, bench)  # noqa: E731
        what = path.name
    elif magic(path):
        shutil.copy2(path, copy / path.name)
        run = lambda: check_built([copy / path.name], bench)  # noqa: E731
        what = "built"
    else:
        return none
    key = f"{what}:{fingerprint(copy)}"
    if key not in _cache:  # six files of one project are one check
        if len(_cache) > 200:
            _cache.clear()
        _cache[key] = run()
    out = dict(_cache[key])
    if out["program"] == "p":  # named after the copy
        out["program"] = path.name if what == "archive" else project_of(path, workspace).name
    return out


def needs_trying(found: dict, path: Path, workspace: Path, cache: Path) -> bool:
    """A program that takes single keys and starts, but that nobody has used with keys since
    its code last changed. Whatever it is: starting says nothing about its controls."""
    targets = found.get("targets") or []
    if found.get("status") not in ("passed", "unchecked") or not any(t["status"] == "passed" for t in targets):
        return False
    takes_keys = any(t.get("keys") for t in targets)
    if not takes_keys and not any(t["target"] == LINUX for t in targets):
        takes_keys = reads_keys(project_of(path, workspace), SKIP)  # only a Windows program: go by its source
    return takes_keys and untried(cache, workspace, SKIP)


async def check(path: Path, *, workspace: Path, work: Path, env: dict[str, str], python: Path,
                cache: Path, seconds: float = SECONDS) -> dict:
    """Check one file about to be sent. One at a time: builds and Wine need the memory."""
    scratch = work / ".launch" / uuid.uuid4().hex[:12]
    async with _lock:
        try:
            found = await asyncio.to_thread(_check, path, workspace, scratch, Bench(env, python, cache, seconds, scratch))
            return found | {"untried": True} if needs_trying(found, path, workspace, cache) else found
        finally:
            await asyncio.to_thread(shutil.rmtree, scratch, True)
