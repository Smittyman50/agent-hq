"""Use a terminal program the way a person does: start it, press keys, read the screen.

For anything that runs in a terminal and is used by hand: a menu, a wizard, an editor, a
monitor, a game, a prompt. The try_in_terminal tool gives an agent the screen after each key,
so it sees what a key really does.

Why, seen 2026-12-19: a program was sent with every arrow key broken. Its self-test called the
function that names a key and printed PASS; the loop that reads keys, which had the bug, was
never run. Piping keys into it proved only that it quits. Nobody had pressed a key and looked.

The program gets a real terminal (a pty), emulated with pyte. The launch check asks `untried`
whether a program that reads keys has been tried since its code last changed.

Seen 2026-12-20: a game in raw mode wrote each row with a bare \n, which there only moves down,
so every row started where the last one ended and the board came out as a staircase. The agent
called it fine: its picture was taken after Quit and showed only the goodbye line. Now a
staircase is said in so many words, and the picture is of the last screen before the program
ended.
"""

from __future__ import annotations

import fcntl
import html
import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import termios
import threading
import time
from pathlib import Path

COLS, ROWS = 100, 30
MAX_KEYS = 60
MAX_SECONDS = 120.0
FIRST_WAIT = 10.0   # for a first picture: a program may compile or load first
SHOWN = 6           # changed lines shown per key
STAIRS = 3          # rows that start where the last one ended before it's called a staircase

_NAMED = {"enter": b"\r", "return": b"\r", "tab": b"\t", "space": b" ", "escape": b"\x1b", "esc": b"\x1b",
          "backspace": b"\x7f", "delete": b"\x1b[3~", "insert": b"\x1b[2~", "pageup": b"\x1b[5~",
          "pagedown": b"\x1b[6~", "shift+tab": b"\x1b[Z"}
_ARROWS = {"up": b"A", "down": b"B", "right": b"C", "left": b"D", "home": b"H", "end": b"F"}
_FUNCTION = dict(zip((f"f{i}" for i in range(1, 13)), (b"\x1bOP", b"\x1bOQ", b"\x1bOR", b"\x1bOS", b"\x1b[15~", b"\x1b[17~",
                     b"\x1b[18~", b"\x1b[19~", b"\x1b[20~", b"\x1b[21~", b"\x1b[23~", b"\x1b[24~")))
_APP_CURSOR = 1 << 5  # DECCKM as pyte keeps it: arrows are then sent as ESC O A
# What moves the cursor to a column of its own choosing: \r, or CUP, HVP, CHA, VPA, CUB.
_PLACES = re.compile(rb"\r|\x1b\[[\d;]*[HfGdD]|\x1b8")
_WAIT = re.compile(r"^wait[: ]\s*(\d+(?:\.\d+)?)$", re.I)

# Code that reads single keys from a terminal, in the languages agents write most. Only for
# a program that can't be watched on Linux; otherwise its terminal's mode says so.
READS_KEYS = re.compile(
    r"\bterm\.MakeRaw\b|\bSetConsoleMode\b|\bReadConsoleInput|\btcsetattr\b|\btty\.set(?:raw|cbreak)\b|\benable_raw_mode\b"
    r"|\bsetRawMode\b|\bmsvcrt\.(?:getch|getwch|kbhit)\b|\bConsole\.ReadKey\b|\bstty\s+(?:raw|-icanon|cbreak)"
    r"|\b(?:import|from)\s+(?:curses|textual|prompt_toolkit|urwid|blessed|asciimatics|npyscreen)\b"
    r"|(?:charmbracelet/bubbletea|gdamore/tcell|nsf/termbox-go|rivo/tview|eiannone/keyboard|jroimartin/gocui)"
    r"|\b(?:crossterm|ratatui|termion|cursive)::")
SOURCES = (".py", ".go", ".rs", ".js", ".mjs", ".ts", ".c", ".h", ".cpp", ".cc", ".cs", ".rb", ".sh", ".java", ".kt", ".pl", ".lua", ".php")


def keystroke(key: str, app_cursor: bool = False) -> bytes:
    """What a terminal sends for a key: a name (Up, Enter, Ctrl+C, F5), else the text itself."""
    low = key.strip().lower().replace(" ", "")
    if low in _ARROWS:
        return (b"\x1bO" if app_cursor else b"\x1b[") + _ARROWS[low]
    if low in _NAMED:
        return _NAMED[low]
    if low in _FUNCTION:
        return _FUNCTION[low]
    if m := re.fullmatch(r"(?:ctrl|control|c)[+-]([a-z\[\]\\])", low):
        return bytes([ord(m[1].upper()) & 0x1F])
    if m := re.fullmatch(r"alt\+(.)", low):
        return b"\x1b" + m[1].encode()
    return key.encode()


def raw_mode(fd: int) -> bool:
    """Whether the program on this terminal takes keys one by one rather than whole lines."""
    try:
        return not termios.tcgetattr(fd)[3] & termios.ICANON
    except termios.error:
        return False


class Session:
    """One program on one terminal."""

    def __init__(self, command: str, cwd: Path, env: dict[str, str], cols: int, rows: int) -> None:
        import pyte

        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.screen = pyte.Screen(cols, rows)
        # Programs ask the terminal things (where is the cursor?) and wait for the answer.
        self.screen.write_process_input = lambda data: self.send(data.encode())
        self.stream = pyte.ByteStream(self.screen)
        self.reads_keys = False
        self.stairs = 0  # rows begun mid-line by a bare \n (see _feed)
        self._pending: tuple[int, int] | None = None  # where a bare \n from mid-line left off
        self._last = b""
        try:
            self.proc = subprocess.Popen(
                ["bash", "-c", command], cwd=cwd, env=env | {"TERM": "xterm-256color", "COLUMNS": str(cols), "LINES": str(rows)},
                stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(slave)

    def send(self, data: bytes) -> None:
        try:
            os.write(self.master, data)
        except OSError:
            pass  # it's gone

    def lines(self) -> list[str]:
        return [x.rstrip() for x in self.screen.display]

    def read(self, seconds: float, quiet: float = 0.0) -> bool:
        """Take its output for this long, or until it has been quiet for `quiet` seconds after
        saying something. Whether it said anything."""
        end, said, last = time.monotonic() + seconds, False, time.monotonic()
        while (now := time.monotonic()) < end:
            if quiet and said and now - last >= quiet:
                break
            self.reads_keys |= raw_mode(self.master)
            if not select.select([self.master], [], [], 0.05)[0]:
                if self.proc.poll() is not None:
                    break
                continue
            try:
                data = os.read(self.master, 65536)
            except OSError:
                break
            if not data:
                break
            said, last = True, time.monotonic()
            self._feed(data)
        return said

    def _feed(self, data: bytes) -> None:
        """Feed the emulator, counting rows that begin where the last one ended: after a \n
        that isn't after a \r, from past the first column, text goes on in the next row
        further right, with no \r or cursor move between. In raw mode the terminal adds no
        \r, so the rows of a board drawn that way step to the right (Windows consoles hide
        it). Colour codes in between don't matter; a program that places its cursor does."""
        pieces = data.split(b"\n")
        for i, piece in enumerate(pieces):
            if i:  # a \n came before this piece
                before = pieces[i - 1][-1:] if pieces[i - 1] else self._last
                at = (self.screen.cursor.y, self.screen.cursor.x)
                self._safe_feed(b"\n")
                self._pending = at if before != b"\r" and at[1] > 0 else None
                self._last = b"\n"
            if not piece:
                continue
            if self._pending is not None and not _PLACES.search(piece):
                y, x = self._pending
                self._safe_feed(piece)
                if self.screen.cursor.y == min(y + 1, self.screen.lines - 1) and self.screen.cursor.x > x:
                    self.stairs += 1
            else:
                self._safe_feed(piece)
            self._pending = None
            self._last = piece[-1:]

    def _safe_feed(self, data: bytes) -> None:
        try:
            self.stream.feed(data)
        except Exception:  # a sequence the emulator doesn't know: the rest still counts
            pass

    def ended(self, grace: float = 0.0) -> bool:
        if grace:
            try:
                self.proc.wait(timeout=grace)
            except subprocess.TimeoutExpired:
                pass
        return self.proc.poll() is not None

    def close(self) -> None:
        try:
            os.killpg(self.proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        self.proc.wait()
        os.close(self.master)


def _show(lines: list[str]) -> str:
    return "\n".join(lines).rstrip()


def _changes(before: list[str], after: list[str]) -> dict:
    rows = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    return {"changed_lines": len(rows),
            "changes": [{"line": i + 1, "before": before[i], "after": after[i]} for i in rows[:SHOWN]]}


def use(command: str, keys: list[str], *, cwd: Path, env: dict[str, str], wait: float = 0.5, cols: int = COLS,
        rows: int = ROWS, picture: Path | None = None, stop: threading.Event | None = None) -> dict:
    """Start a command, press the keys one at a time and report the screen. See try_in_terminal."""
    cols, rows = max(20, min(int(cols), 250)), max(5, min(int(rows), 100))
    wait = max(0.05, min(float(wait), 10.0))
    end = time.monotonic() + MAX_SECONDS
    s = Session(command, cwd, env, cols, rows)
    try:
        # Its first picture: something on the screen that isn't still being drawn.
        until = time.monotonic() + FIRST_WAIT
        while time.monotonic() < until and not any(s.lines()) and not s.ended():
            s.read(0.5, quiet=0.2)
        s.read(1.0, quiet=0.4)
        begin = s.lines()
        s.read(0.8)
        alone = s.lines() != begin and not s.ended()
        steps, left = [], []
        live = svg(s.screen) if picture is not None and not s.ended() else None  # last screen while it ran
        live_lines = s.lines()
        for i, key in enumerate(keys[:MAX_KEYS]):
            if s.ended() or time.monotonic() > end or (stop and stop.is_set()):
                left = list(keys[i:])
                break
            before = s.lines()
            live_lines = before
            if picture is not None:
                live = svg(s.screen)
            if m := _WAIT.match(key):
                s.read(min(float(m[1]), 30.0))
            else:
                s.send(keystroke(key, _APP_CURSOR in s.screen.mode))
                s.read(wait)
            steps.append({"key": key, **_changes(before, s.lines())})
        over = s.ended(0.3 if keys else 0)
        out = {"screen_at_start": _show(begin), "moves_by_itself": alone, "steps": steps,
               "screen_at_end": _show(s.lines()), "reads_single_keys": s.reads_keys,
               "exit_code": s.proc.returncode if over else None, "still_running": not over}
        if over and steps and live_lines != s.lines():
            # A program that quit leaves a goodbye, not what it looked like: show both.
            out["last_screen_while_running"] = _show(live_lines)
        if s.stairs >= STAIRS:
            out["staircase"] = (
                f"{s.stairs} rows began where the row above ended instead of at the left edge: the "
                "program ends lines with \\n alone. In raw mode \\n only moves down, so end each line "
                "with \\r\\n (or place the cursor at each row). Linux and macOS terminals show it like "
                "this; Windows consoles can hide it. Fix it before calling the screen right.")
        if left:
            out["not_pressed"] = left
        if steps:
            out["note"] = ("Check that each key did what it should, not only that something changed."
                           + (" This screen also changes without keys, so a change may not be the key's doing." if alone else ""))
        if picture is not None:
            ran_out = over and live is not None and "last_screen_while_running" in out
            out["picture"] = _picture(live if ran_out else svg(s.screen), picture)
            if ran_out:
                out["picture_of"] = "the last screen before it ended (the screen at the end is its goodbye)"
        return out
    finally:
        s.close()


# ------------------------------------------------------------------- a picture of the screen

_PALETTE = {"black": "#0c0c0c", "red": "#c50f1f", "green": "#13a10e", "brown": "#c19c00", "blue": "#0037da",
            "magenta": "#881798", "cyan": "#3a96dd", "white": "#cccccc", "brightblack": "#767676", "brightred": "#e74856",
            "brightgreen": "#16c60c", "brightbrown": "#f9f1a5", "brightyellow": "#f9f1a5", "brightblue": "#3b78ff",
            "brightmagenta": "#b4009e", "bfightmagenta": "#b4009e", "brightcyan": "#61d6d6", "brightwhite": "#f2f2f2"}
_BLOCKS = {"█": (0, 0, 1, 1), "▀": (0, 0, 1, .5), "▄": (0, .5, 1, .5), "▌": (0, 0, .5, 1), "▐": (.5, 0, .5, 1)}
CELL_W, CELL_H = 9, 18


def _colour(name: str, default: str, bold: bool = False) -> str:
    if name == "default":
        return default
    if bold and f"bright{name}" in _PALETTE:
        name = f"bright{name}"
    return _PALETTE.get(name) or (f"#{name}" if re.fullmatch(r"[0-9a-fA-F]{6}", name) else default)


def svg(screen) -> str:
    """The screen with its colours, as a terminal window would draw it."""
    w, h = screen.columns * CELL_W, screen.lines * CELL_H
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}"><rect width="{w}" height="{h}" fill="#0c0c0c"/>'
           f'<g font-family="DejaVu Sans Mono, monospace" font-size="15">']
    for y in range(screen.lines):
        for x in range(screen.columns):
            c = screen.buffer[y][x]
            fg, bg = _colour(c.fg, "#cccccc", c.bold), _colour(c.bg, "#0c0c0c")
            if c.reverse:
                fg, bg = bg, fg
            px, py = x * CELL_W, y * CELL_H
            if bg != "#0c0c0c":
                out.append(f'<rect x="{px}" y="{py}" width="{CELL_W}" height="{CELL_H}" fill="{bg}"/>')
            if c.data in _BLOCKS:
                bx, by, bw, bh = _BLOCKS[c.data]
                out.append(f'<rect x="{px + bx * CELL_W}" y="{py + by * CELL_H}" width="{bw * CELL_W}" '
                           f'height="{bh * CELL_H}" fill="{fg}"/>')
            elif c.data.strip():
                out.append(f'<text x="{px}" y="{py + 14}" fill="{fg}">{html.escape(c.data)}</text>')
    return "".join(out) + "</g></svg>"


def _picture(drawing: str, path: Path) -> str:
    if not shutil.which("rsvg-convert"):
        return "not made: this workbench can't draw pictures of the screen"
    path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["rsvg-convert", "-o", str(path)], input=drawing.encode(), capture_output=True, timeout=60)
    return "saved" if r.returncode == 0 else f"not made: {r.stderr.decode(errors='replace')[:200]}"


# ------------------------------------------------------------------- has it been tried?

def _sources(root: Path, skip: set[str]):
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip and not d.startswith(".")]
        for n in names:
            if n.lower().endswith(SOURCES):
                yield Path(base) / n


def reads_keys(root: Path, skip: set[str]) -> bool:
    for i, p in enumerate(_sources(root, skip)):
        if i >= 400:
            break
        try:
            if READS_KEYS.search(p.read_text(errors="replace")[:400_000]):
                return True
        except OSError:
            pass
    return False


def _mark(cache: Path, root: Path) -> Path:
    return cache / "tried" / root.name


def tried(cache: Path, root: Path) -> None:
    """A program in this workspace was used with keys just now."""
    p = _mark(cache, root)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.touch()


def untried(cache: Path, root: Path, skip: set[str]) -> bool:
    """Whether the workspace's code changed since a program in it was last used with keys."""
    p = _mark(cache, root)
    if not p.exists():
        return True
    when = p.stat().st_mtime
    return any(f.stat().st_mtime > when for f in _sources(root, skip) if f.exists())
