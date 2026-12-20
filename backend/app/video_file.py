"""Reads and cuts video files for app/video.py, as a program of its own: FFmpeg (PyAV) must never
be loaded into an Agent HQ process.

Why, seen 2026-12-20: FFmpeg's scaler keeps threads. When Agent HQ then started any program
(a workbench tool, a stdio tool server), Python sometimes freed that scaler in the forked
child, where those threads don't exist, and the child and its event loop hung for good. On its own, a
damaged video can't take a worker down either, and one that takes too long can be stopped.

Takes the video on stdin and {"do": "info"} or {"do": "clip", "start", "end", "most"} as its
argument; writes one line of JSON, then the clip's bytes.
"""

from __future__ import annotations

import io
import json
import sys
from fractions import Fraction

import av

MAX_SIDE = 1280          # of a rewritten clip: text on a screen recording stays readable
SLOWED = ((15, 4), (30, 2))   # up to this many seconds: shown this many times slower
SEND_AS_IS = {"mp4": "video/mp4", "webm": "video/webm"}


class VideoError(ValueError):
    pass


def clock(seconds: float) -> str:
    return f"{int(seconds) // 60}:{int(seconds) % 60:02d}"


def _open(data: bytes):
    """The file and its video track, or VideoError."""
    try:
        box = av.open(io.BytesIO(data))
    except (av.FFmpegError, ValueError) as e:
        raise VideoError("it isn't a video that can be opened") from e
    if not box.streams.video or box.format.name in ("image2", "png_pipe", "jpeg_pipe", "webp_pipe", "bmp_pipe"):
        box.close()
        raise VideoError("it has no video in it")
    return box, box.streams.video[0]


def _length(box, track) -> float:
    if box.duration:
        return box.duration / 1_000_000
    if track.duration and track.time_base:
        return float(track.duration * track.time_base)
    return 0.0  # some recordings don't say


def info(data: bytes) -> dict:
    box, track = _open(data)
    with box:
        return {"seconds": _length(box, track), "width": track.codec_context.width, "height": track.codec_context.height}


def clip(data: bytes, start: float | None, end: float | None, most: float) -> tuple[dict, bytes]:
    """The video, or the part of it asked for, ready to send to a model."""
    begin = start or 0.0
    box, track = _open(data)
    with box:
        total = _length(box, track)
        if total and begin >= total:
            raise VideoError(f"it's only {clock(total)} long")
        stop = min(end if end is not None else float("inf"), begin + most, total or float("inf"))
        if stop <= begin:
            raise VideoError("end has to come after start")
        kind = next((k for k in SEND_AS_IS if k in box.format.name.split(",")), None)
        if kind == "mp4" and data[4:12] == b"ftypqt  ":  # the same reader; not every server's
            kind = None
        if kind == "webm" and data[:64].find(b"webm") < 0:  # Matroska, likewise
            kind = None
        track.thread_type = "AUTO"
        if begin:
            box.seek(int(begin * av.time_base))
        frames = box.decode(track)
        try:
            frame = next(frames)
        except (StopIteration, av.FFmpegError) as e:
            raise VideoError("no picture in it could be read") from e
        turn = int(getattr(frame, "rotation", 0) or 0) % 360
        length = stop - begin
        slow = next((x for upto, x in SLOWED if length <= upto), 1)
        if kind and not begin and total and stop >= total and not turn and slow == 1:
            return {"mime": SEND_AS_IS[kind], "start": 0.0, "end": total, "total": total, "slow": 1}, data

        rate = 8 if length <= 30 else 4 if length <= 120 else 2
        per_second = rate * slow  # pictures taken per second of the video
        buf, shown, at = io.BytesIO(), 0, begin
        with av.open(buf, "w", format="mp4") as out:
            enc = None

            def put(pic) -> None:
                nonlocal enc, shown
                if enc is None:
                    enc = out.add_stream("libx264", rate=rate, options={"preset": "veryfast", "crf": "24"})
                    enc.codec_context.width, enc.codec_context.height = pic.width, pic.height
                    enc.codec_context.pix_fmt = "yuv420p"
                pic.pts, pic.time_base = shown, Fraction(1, rate)
                out.mux(enc.encode(pic))
                shown += 1

            def sized(f):
                w, h = f.width, f.height
                scale = min(1.0, MAX_SIDE / max(w, h))
                w, h = max(2, int(w * scale) // 2 * 2), max(2, int(h * scale) // 2 * 2)
                if not turn:
                    return f.reformat(width=w, height=h, format="yuv420p")
                img = f.to_image(width=w, height=h).rotate(turn, expand=True)
                return av.VideoFrame.from_image(img).reformat(format="yuv420p")

            # Evenly spaced pictures: each stays until the next one's time.
            last = frame
            try:
                while frame is not None:
                    t = frame.time if frame.time is not None else at
                    if t >= stop:
                        break
                    while begin + shown / per_second < t:
                        put(sized(last))
                    last, at = frame, t
                    frame = next(frames, None)
            except av.FFmpegError:  # damaged further on: what was read still counts
                frame = None
            if total == 0 or frame is None and at < stop - 2:
                stop = min(stop, at + 1 / per_second)
            while shown == 0 or begin + shown / per_second < stop:
                put(sized(last))
            out.mux(enc.encode(None))
    return {"mime": "video/mp4", "start": begin, "end": stop, "total": total or stop, "slow": slow}, buf.getvalue()


def main() -> None:
    want, data = json.loads(sys.argv[1]), sys.stdin.buffer.read()
    body = b""
    try:
        if want["do"] == "info":
            head = info(data)
        else:
            head, body = clip(data, want.get("start"), want.get("end"), want["most"])
    except VideoError as e:
        head = {"error": str(e)}
    sys.stdout.buffer.write(json.dumps(head).encode() + b"\n" + body)


if __name__ == "__main__":
    main()
