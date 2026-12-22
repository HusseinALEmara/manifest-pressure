#!/usr/bin/env python3
"""Which frames to drop, and the numbers that stand in their place (GPL-3.0).

Before a chunk is encoded, the painter (painter.py) is tried out on it. From each kept frame the
planner tries to drop 1, 2, 3, 4, 5 or 7 frames, lets the painter draw the middle (the hardest place),
and compares the drawing with the real frame. The longest run the painter can redraw is dropped. A quiet scene loses
7 frames of 8; a scene with fast hands or flames loses few or none.

Judging the whole picture by its average would let a small face or hand be ruined inside a good
background. So the worst tenth of the picture is judged as well, and the worst fiftieth: the size of a
hand, a leg or a flame. Nothing has to be recognised for that. Whatever the painter fails at counts.

What was dropped is stored as one number per kept frame: how many frames are missing after it.
`MPGAPS:1:1920x1080:30/1:0*3.4*12.2` means: the film was 1920x1080 at 30 frames a second; 3 kept
frames have nothing missing after them, 12 have 4 missing after each, one has 2 missing. The player
draws exactly that many frames and shares the time among them, so the film is whole again.
"""
from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable
from fractions import Fraction
from pathlib import Path
from typing import NamedTuple

GAPS_PREFIX = "MPGAPS:1:"
RUNS = (1, 2, 3, 4, 5, 7)  # how many frames in a row may be dropped
MAX_LOSS = 0.04  # 1 - structural similarity of the painted frame, over the whole picture
MAX_LOSS_TENTH = 0.20  # the same over the worst tenth of the picture
# And over its worst fiftieth, by how long the fault would stay on the screen: a smudged finger is not
# seen for one frame, but a half-transparent leg is seen for seven.
MAX_LOSS_SMALL = {1: 0.50, 2: 0.40, 3: 0.25, 4: 0.12, 5: 0.09, 7: 0.07}
MAX_FLASH = 8.0  # brightness levels a dropped frame may differ from its neighbours' average
PLAN_SIZE = (480, 270)
MAX_FRAMES = 5_000_000  # 23 hours at 60 frames per second: a longer list is a damaged or hostile file


# --- The compact tag ---

class Gaps(NamedTuple):
    """What a file needs to become whole again."""

    width: int  # of the source
    height: int
    rate: Fraction  # frames per second of the source
    missing: list[int]  # frames missing after each kept frame


def encode_gaps(gaps: Gaps) -> str:
    """-> the metadata tag."""
    parts: list[str] = []
    at, missing = 0, gaps.missing
    while at < len(missing):
        end = at
        while end < len(missing) and missing[end] == missing[at]:
            end += 1
        parts.append(str(missing[at]) if end - at == 1 else f"{missing[at]}*{end - at}")
        at = end
    rate = f"{gaps.rate.numerator}/{gaps.rate.denominator}"
    return f"{GAPS_PREFIX}{gaps.width}x{gaps.height}:{rate}:{'.'.join(parts)}"


def decode_gaps(tag: str) -> Gaps:
    """The metadata tag -> what was dropped. Raises ValueError on a damaged tag."""
    if not tag.startswith(GAPS_PREFIX):
        raise ValueError("not a list of gaps")
    size, rate, counts = tag[len(GAPS_PREFIX):].split(":")
    width, height = (int(side) for side in size.split("x"))
    above, below = (int(n) for n in rate.split("/"))
    if not (0 < width <= 16384 and 0 < height <= 16384 and above > 0 and below > 0):
        raise ValueError("impossible size or rate")
    missing: list[int] = []
    for part in counts.split("."):
        count, _, times = part.partition("*")
        number, repeat = int(count), int(times or 1)
        if not 0 <= number <= max(RUNS) or repeat < 1 or len(missing) + repeat > MAX_FRAMES:
            raise ValueError(f"impossible gap: {part}")
        missing += [number] * repeat
    return Gaps(width, height, Fraction(above, below), missing)


def read_gaps(video: Path) -> Gaps | None:
    """The gaps stored in a file, or None when it has none (or a damaged list)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(video)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False).stdout
    try:
        for value in json.loads(out).get("format", {}).get("tags", {}).values():
            if str(value).startswith(GAPS_PREFIX):
                return decode_gaps(str(value))
    except (ValueError, AttributeError):  # json errors are ValueErrors too
        pass
    return None


def gaps_of(kept: list[int], total: int) -> list[int]:
    """Numbers of the kept frames -> how many are missing after each."""
    return [b - a - 1 for a, b in zip(kept, [*kept[1:], total])]


# --- Choosing the frames ---

class Judge:
    """Tries the painter on small copies of the source frames and measures what would be lost."""

    def __init__(self) -> None:
        import cv2

        from manifest_pressure.painter import Painter

        self._cv2 = cv2
        self._painter = Painter(*PLAN_SIZE)

    def good(self, frames, first: int, last: int) -> bool:
        """Can the frames between these two be dropped?"""
        motion = self._painter.motion(frames[first], frames[last])
        max_small = MAX_LOSS_SMALL[last - first - 1]
        # With an even number of frames two are in the middle.
        for n in {(first + last) // 2, (first + last + 1) // 2}:
            whole, tenth, small = self.loss(frames, first, last, n, motion)
            if whole > MAX_LOSS or tenth > MAX_LOSS_TENTH or small > max_small:
                return False
        return True

    def loss(self, frames, first: int, last: int, n: int, motion) -> tuple[float, float, float]:
        """What is lost when frame `n` is painted: over the whole picture, its worst tenth, its worst fiftieth."""
        import numpy as np

        drawn = self._painter.paint(frames[first], frames[last], motion, (n - first) / (last - first))
        height = PLAN_SIZE[1]
        lost = 1.0 - self._similarity(frames[n][:height], drawn[:height])
        blocks = np.sort(self._cv2.resize(lost, (30, 17), interpolation=self._cv2.INTER_AREA).ravel())
        return float(lost.mean()), float(blocks[-51:].mean()), float(blocks[-10:].mean())  # of 510 blocks

    def _similarity(self, a, b):
        """Structural similarity (SSIM) around every pixel."""
        a, b = a.astype("float32"), b.astype("float32")
        mean = lambda x: self._cv2.blur(x, (7, 7))  # noqa: E731
        ma, mb = mean(a), mean(b)
        va, vb, both = mean(a * a) - ma * ma, mean(b * b) - mb * mb, mean(a * b) - ma * mb
        return ((2 * ma * mb + 6.5) * (2 * both + 58.5)) / ((ma * ma + mb * mb + 6.5) * (va + vb + 58.5))


class _Reel:
    """The frames of a chunk by number, holding only the few that are still needed."""

    def __init__(self, frames: Iterable) -> None:
        self._source = iter(frames)
        self._held: dict[int, tuple] = {}
        self._read = 0

    def has(self, n: int) -> bool:
        while self._read <= n:
            frame = next(self._source, None)
            if frame is None:
                return False
            self._held[self._read] = (frame, _fields(frame))
            self._read += 1
        return True

    def __getitem__(self, n: int):
        return self._held[n][0]

    def fields(self, n: int):
        return self._held[n][1]

    def forget_before(self, n: int) -> None:
        for old in [k for k in self._held if k < n]:
            del self._held[old]


def _fields(frame):
    """Average brightness of 6 x 5 fields: enough to notice a flash."""
    width, height = PLAN_SIZE
    return frame[:height].reshape(5, height // 5, 6, width // 6).mean(axis=(1, 3), dtype="float32")


def _flashes(reel: _Reel, first: int, last: int) -> bool:
    """Does a frame in between light up or go dark in a way its two neighbours do not show?"""
    a, b = reel.fields(first), reel.fields(last)
    for n in range(first + 1, last):
        share = (n - first) / (last - first)
        if float(abs(reel.fields(n) - a * (1 - share) - b * share).max()) > MAX_FLASH:
            return True
    return False


def choose_frames(frames: Iterable, scene_starts: Iterable[int] = ()) -> tuple[list[int], int]:
    """(numbers of the frames to keep, how many frames there were).

    The first, the last, and the frames on both sides of a cut are always kept.
    """
    reel, judge, cuts = _Reel(frames), Judge(), set(scene_starts)
    if not reel.has(0):
        return [], 0
    kept, at = [0], 0
    while reel.has(at + 1):
        step = 1
        for run in RUNS:
            end = at + run + 1
            if not reel.has(end) or any(n in cuts for n in range(at + 1, end + 1)):
                break
            if _flashes(reel, at, end) or not judge.good(reel, at, end):
                break
            step = run + 1
        at += step
        kept.append(at)
        reel.forget_before(at)
    return kept, at + 1


def small_frames(input_args: list[str]):
    """Every frame of a chunk, small, in the decoder's own layout. `input_args` are ffmpeg's input options."""
    import numpy as np

    width, height = PLAN_SIZE
    size = width * height * 3 // 2
    proc = subprocess.Popen(
        ["ffmpeg", "-v", "error", *input_args, "-map", "0:v:0", "-an", "-sn", "-vf", f"scale={width}:{height}:flags=area",
         "-fps_mode", "passthrough", "-pix_fmt", "yuv420p", "-f", "rawvideo", "pipe:1"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while len(raw := proc.stdout.read(size)) == size:
            yield np.frombuffer(raw, np.uint8).reshape(height * 3 // 2, width)
        if proc.wait() != 0:
            raise RuntimeError("ffmpeg could not read this part of the video")
    finally:
        proc.kill()
        proc.wait()


# --- Telling ffmpeg ---

def select_filter(kept: list[int]) -> str:
    """An ffmpeg `select` filter that passes exactly these frames."""
    runs: list[list[int]] = []
    for n in kept:
        if runs and n == runs[-1][1] + 1:
            runs[-1][1] = n
        else:
            runs.append([n, n])

    def tree(lo: int, hi: int) -> str:  # a search tree: ffmpeg evaluates it for every frame
        if hi - lo == 1:
            a, b = runs[lo]
            return f"eq(n,{a})" if a == b else f"between(n,{a},{b})"
        mid = (lo + hi) // 2
        return f"if(lt(n,{runs[mid][0]}),{tree(lo, mid)},{tree(mid, hi)})"

    return f"select='{tree(0, len(runs))}'"
