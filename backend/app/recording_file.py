"""Turns a recording of a voice into the WAV a speech server clones from, and says what's wrong
with it. A program of its own for app/speech_servers.py: FFmpeg (PyAV) must never be loaded into
an Agent HQ process (app/video_file.py says why).

    python recording_file.py [the most seconds of speech it may have [the most to aim for]]
    python recording_file.py wav      only turns it into a WAV (16 kHz), for a server that listens

Takes the recording on stdin (anything FFmpeg reads: WAV, MP3, M4A, WebM, a phone's video);
writes one line of JSON, then the WAV: 24 kHz, mono, 16-bit, silence cut from both ends.
"""

from __future__ import annotations

import array
import io
import json
import math
import sys
import wave

import av

RATE = 24_000
FRAME = RATE // 50          # 20 ms
SHORTEST, LONGEST = 3.0, 30.0
BEST = (8.0, 20.0)          # when the aim is LONGEST at most; else the longer half of the aim


class RecordingError(ValueError):
    pass


def _samples(data: bytes, longest: float, rate: int = RATE) -> array.array:
    out = array.array("h")
    try:
        with av.open(io.BytesIO(data)) as box:
            if not box.streams.audio:
                raise RecordingError("there's no sound in it")
            to = av.AudioResampler(format="s16", layout="mono", rate=rate)
            for frame in box.decode(box.streams.audio[0]):
                for f in to.resample(frame):
                    out.frombytes(bytes(f.planes[0])[:f.samples * 2])
                if len(out) > 10 * 60 * rate:
                    raise RecordingError(f"it's too long: {longest:g} seconds is the most that can be used")
            for f in to.resample(None):
                out.frombytes(bytes(f.planes[0])[:f.samples * 2])
    except (av.FFmpegError, ValueError) as e:
        if isinstance(e, RecordingError):
            raise
        raise RecordingError("it isn't a sound file that can be read") from e
    if not out:
        raise RecordingError("there's no sound in it")
    return out


def _db(x: float) -> float:
    return 20 * math.log10(max(x, 1) / 32768)


def prepare(data: bytes, longest: float = LONGEST, aim: float = LONGEST) -> tuple[dict, bytes]:
    best = BEST if aim <= LONGEST else (aim / 2, aim)
    s = _samples(data, longest)
    levels = [_db(math.sqrt(sum(x * x for x in s[i:i + FRAME]) / FRAME)) for i in range(0, len(s) - FRAME + 1, FRAME)]
    ranked = sorted(levels)
    loud = ranked[int(len(ranked) * 0.9)] if ranked else -99
    if loud < -60:
        raise RecordingError("it's silent, or nearly")
    voiced = [i for i, x in enumerate(levels) if x > max(loud - 25, -55)]
    first, last = max(0, voiced[0] - 10), min(len(levels), voiced[-1] + 11)   # 0.2 s kept around it
    s = s[first * FRAME:last * FRAME]
    seconds = len(s) / RATE
    if seconds < SHORTEST:
        raise RecordingError(f"it has only {seconds:.1f} seconds of speech: use {best[0]:g} to {best[1]:g}")
    if seconds > longest:
        raise RecordingError(f"it's {seconds:.0f} seconds long, and {longest:g} is the most that can be used")
    advice = []
    if seconds < best[0]:
        advice.append(f"It's short ({seconds:.0f} seconds). {best[0]:g} to {best[1]:g} seconds sound more like the person.")
    elif seconds > best[1]:
        advice.append(f"It's long ({seconds:.0f} seconds), so each reply takes longer to start. {best[0]:g} to {best[1]:g} is enough.")
    if sum(1 for x in s if abs(x) >= 32_600) > len(s) * 0.0005:
        advice.append("It's too loud in places and crackles there. Record again further from the microphone.")
    if loud < -35:
        advice.append("It's quiet. Record closer to the microphone.")
    kept = sorted(levels[first:last])
    if loud - kept[int(len(kept) * 0.05)] < 25:  # the quietest moments are the room; a quiet one is 35 or more below
        advice.append("There's a lot of background noise, and the voice will pick it up. A quiet room helps.")
    return {"seconds": round(seconds, 1), "advice": advice}, _wav(s, RATE)


def _wav(s: array.array, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(s.tobytes())
    return buf.getvalue()


def main() -> None:
    body = b""
    try:
        if sys.argv[1:] == ["wav"]:
            head, body = {}, _wav(_samples(sys.stdin.buffer.read(), 600, 16_000), 16_000)
        else:
            head, body = prepare(sys.stdin.buffer.read(), *map(float, sys.argv[1:3]))
    except RecordingError as e:
        head = {"error": str(e)}
    sys.stdout.buffer.write(json.dumps(head).encode() + b"\n" + body)


if __name__ == "__main__":
    main()
