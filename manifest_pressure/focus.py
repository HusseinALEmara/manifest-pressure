"""Where a viewer looks, and how small a film is made.

A camera that walks through a forest moves every leaf of every picture. An encoder must write all of that anew, while the
eye follows the person and cannot read detail that rushes past. So the pictures are prepared before they are written:

* `Attention` finds what the eye rests on: whatever the camera follows (it stands still while the surroundings move), and
  skin. With a camera that stands still everything is kept: what does not move costs next to nothing. Where there is nobody, the
  place itself is what one looks at, and it is softened only a little.
* `KERNEL` makes the picture smaller and, where nobody looks, softer, on the graphics processor. It works on
  every picture of the film. Where there is none, or its driver fails, `filters` does the same on the processor.
* `ladder` lists the ways of writing a film, from the largest file to the smallest. A trial on the film itself (gpu.py)
  takes the first that is small enough.

What was measured: ALGORITHMS.md, section 6.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Iterator
from functools import lru_cache
from math import ceil
from pathlib import Path
from typing import NamedTuple

MAP_SIZE = (320, 180)  # of the copy on which motion is measured, and of the map
MAP_RATE = 10  # maps per second
SMALLEST = 720  # the short side of a picture is never made smaller than this
STANDS = 0.45  # what moves less than this part of the surroundings' motion is followed by the camera
SLOW, QUICK = 0.5, 1.6  # pixels of the small copy per map: below the first nothing is softened, from the second everything
SOMEBODY = (0.02, 0.06)  # part of the picture: less than the first is nobody, more than the second surely somebody
NOBODY = 0.8  # how much is kept of every place when there is nobody
RAMP = 0.3  # part of the picture's width over which the softening grows from the edge of the person to its full strength
SMALL_FILM = "small.mkv"
PROBE_SEC = 30


class Look(NamedTuple):
    """One way of writing a film."""

    short: int  # side of the picture; 0: as the source
    crf: int
    soft: float  # blur of the moving surroundings, in pixels of the new picture; 0: none

    def size(self, width: int, height: int) -> tuple[int, int]:
        if not self.short or self.short >= min(width, height):
            return width // 2 * 2, height // 2 * 2
        part = self.short / min(width, height)
        return round(width * part / 2) * 2, round(height * part / 2) * 2


def ladder(width: int, height: int, crf: int, highest: int) -> list[Look]:
    """From the largest file to the smallest.

    Never smaller than 1280x720, and the surroundings are softened only a little: at 960x540 and more softening the forest
    film looked hazy. Writing a little more coarsely, with gentle softening that grows with the distance from the person,
    reached the same size and kept the scene clear (ALGORITHMS.md, section 6)."""
    short = min(width, height)
    middle = (crf + highest + 1) // 2
    steps = [(0, crf, 0.6), (0, middle, 0.8), (1080, middle, 0.8), (900, middle, 0.8), (SMALLEST, middle, 0.8),
             (SMALLEST, (middle + highest) // 2, 1.0), (SMALLEST, highest, 1.0), (SMALLEST, highest, 1.5), (SMALLEST, highest, 2.0)]
    found: list[Look] = []
    for side, strength, soft in steps:
        look = Look(side if side < short else 0, strength, soft)
        if found and look.short == found[-1].short:
            look = look._replace(crf=max(strength, found[-1].crf))
        if look not in found:
            found.append(look)
    return found


# --- What the eye rests on ---

class Attention:
    """Give it the small pictures of a film in order; every `see` returns how much of each place must be kept, 0 to 255."""

    def __init__(self) -> None:
        import cv2
        import numpy as np

        self.cv2, self.np = cv2, np
        self.flow = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
        self.before = None
        self.map = self.somebody = None
        w, h = MAP_SIZE
        x, y = np.meshgrid(np.linspace(-1, 1, w, dtype=np.float32), np.linspace(-1, 1, h, dtype=np.float32))
        self.centre = np.exp(-((x / 0.75) ** 2 + (y / 1.1) ** 2))  # people are filmed near the middle, and reach to the lower edge
        self.close = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (25, 25))

    def around(self, subject):
        """1 on the person, falling smoothly to 0 at RAMP of the picture's width from them: the softening grows with the distance,
        with no line where it begins."""
        cv2, np = self.cv2, self.np
        if not subject.any():
            return subject.astype(np.float32)
        far = cv2.distanceTransform((subject == 0).astype(np.uint8), cv2.DIST_L2, 5) / (RAMP * subject.shape[1])
        near = np.clip(1.0 - far, 0.0, 1.0)
        return (near * near * (3.0 - 2.0 * near)).astype(np.float32)

    def see(self, luma, cb, cr):
        cv2, np = self.cv2, self.np
        before, self.before = self.before, luma.copy()
        if before is None:
            return np.full(luma.shape, 255, np.uint8)
        motion = np.linalg.norm(self.flow.calc(before, luma, None), axis=2)
        around = float(np.percentile(motion, 70))
        moving = min(1.0, max(0.0, (around - SLOW) / (QUICK - SLOW)))
        stands = (motion < STANDS * around).astype(np.float32)
        # (The ratio of the colours of skin is much the same from the lightest to the darkest.)
        skin = ((cr > 135) & (cr < 175) & (cb > 85) & (cb < 127)).astype(np.float32)
        likely = cv2.GaussianBlur(np.maximum(stands, 0.8 * skin), (0, 0), 4) * self.centre
        subject = cv2.morphologyEx((likely > 0.33).astype(np.uint8), cv2.MORPH_CLOSE, self.close)
        subject = cv2.dilate(subject, self.close[8:17, 8:17])
        there = min(1.0, max(0.0, (float(subject.mean()) - SOMEBODY[0]) / (SOMEBODY[1] - SOMEBODY[0])))
        subject = self.around(subject)
        self.somebody = there if self.somebody is None else 0.8 * self.somebody + 0.2 * there  # never from one picture to the next
        now = np.maximum(subject, max(1.0 - moving, NOBODY * (1.0 - self.somebody)))
        # It appears at once and fades slowly: the eye is drawn to change.
        self.map = now if self.map is None else np.maximum(now, 0.8 * self.map + 0.2 * now)
        return np.clip(self.map * 255, 0, 255).astype(np.uint8)


def _small_pictures(source: list[str], chain: str = "[0:v:0]") -> Iterator[tuple]:
    import numpy as np

    w, h = MAP_SIZE
    each = w * h * 3 // 2
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-nostdin", *source, "-filter_complex", f"{chain}{small_filter()}[small]", "-map", "[small]",
                             "-f", "rawvideo", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        while len(data := proc.stdout.read(each)) == each:
            flat = np.frombuffer(data, np.uint8)
            quarter = w * h // 4
            yield (flat[:w * h].reshape(h, w), *(flat[w * h + i * quarter:w * h + (i + 1) * quarter].reshape(h // 2, w // 2).repeat(2, 0).repeat(2, 1) for i in (0, 1)))
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def small_filter() -> str:
    return f"fps={MAP_RATE},scale={MAP_SIZE[0]}:{MAP_SIZE[1]}:flags=fast_bilinear,format=yuv420p"


def write_maps(source: list[str], out: Path, seconds: float, chain: str = "[0:v:0]") -> bool:
    """The maps of a piece of film, as a small film of their own. False: there are none, and nothing is softened."""
    w, h = MAP_SIZE
    try:
        eye = Attention()
        pictures: Iterable = _small_pictures(source, chain)
        maps = [eye.see(*planes) for planes in pictures]
        if not maps:
            return False
        if len(maps) > 1:
            maps[0] = maps[1]
        # Never longer than the piece itself: the pictures would be drawn out to the length of the maps.
        maps = maps[:max(1, ceil(seconds * MAP_RATE) - 1)]
        small = [eye.cv2.resize(m, (w // 2, h // 2), interpolation=eye.cv2.INTER_AREA).tobytes() for m in maps]
        done = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}", "-r", str(MAP_RATE), "-i", "-",
                               "-c:v", "ffv1", str(out)], input=b"".join(m.tobytes() + s + s for m, s in zip(maps, small)),
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return done.returncode == 0 and out.exists()
    except (OSError, ImportError, ValueError):
        return False


# --- Preparing the pictures ---

KERNEL = """// Makes a picture smaller, and softer where nobody looks. maps: 1 = every detail is kept.
__constant sampler_t exact = CLK_NORMALIZED_COORDS_FALSE | CLK_ADDRESS_CLAMP_TO_EDGE | CLK_FILTER_NEAREST;
__constant sampler_t between = CLK_NORMALIZED_COORDS_TRUE | CLK_ADDRESS_CLAMP_TO_EDGE | CLK_FILTER_LINEAR;

void narrow(__write_only image2d_t made, __read_only image2d_t film, __read_only image2d_t maps, int2 way)
{
    int2 at = (int2)(get_global_id(0), get_global_id(1));
    float2 size = convert_float2(get_image_dim(film)), steps = size / convert_float2(get_image_dim(made));
    float2 place = (convert_float2(at) + 0.5f) * steps;
    float keep = read_imagef(maps, between, place / size).x;
    float wide = mix(fmax(SOFT, SHARP), SHARP, keep);  // of the bell, in pixels of the new picture
    float step = way.x ? steps.x : steps.y, centre = (way.x ? place.x : place.y) - 0.5f;
    int first = convert_int(floor(centre)) - (TAPS / 2 - 1);
    int2 start = way.x ? (int2)(first, at.y) : (int2)(at.x, first);
    float4 sum = 0.0f;
    float all = 0.0f;
    for (int i = 0; i < TAPS; i++) {
        float a = (convert_float(first + i) - centre) / (step * wide);
        a *= a;
        // Where detail is kept the bell gets a dark rim, as Lanczos has one: edges stay crisp.
        float w = exp(-0.5f * a) * (1.0f + keep * RIM * (1.0f - a));
        sum += w * read_imagef(film, exact, start + i * way);
        all += w;
    }
    write_imagef(made, at, sum / all);
}

__kernel void across(__write_only image2d_t made, unsigned int index, __read_only image2d_t film, __read_only image2d_t maps)
{
    narrow(made, film, maps, (int2)(1, 0));
}

__kernel void down(__write_only image2d_t made, unsigned int index, __read_only image2d_t film, __read_only image2d_t maps)
{
    narrow(made, film, maps, (int2)(0, 1));
}
"""
SHARP, RIM = 0.5, 0.5
DEVICE = ("-init_hw_device", "opencl=focus:,device_type=gpu", "-filter_hw_device", "focus")


def write_kernel(folder: Path, size: tuple[int, int], made: tuple[int, int], soft: float) -> str:
    """The program for the graphics processor. Returns its name: the colon of a Windows drive would end a filter's option."""
    step = max(size[0] / made[0], size[1] / made[1])
    taps = min(64, max(4, 2 * ceil(2.1 * step * max(soft, SHARP * 1.4))))
    name = f"prepare_{made[0]}_{round(soft * 100)}.cl"
    head = f"#define SOFT {soft:.3f}f\n#define SHARP {SHARP}f\n#define RIM {RIM}f\n#define TAPS {taps}\n"
    (folder / name).write_text(head + KERNEL, encoding="utf-8", newline="\n")
    return name


def filters(film: str, maps: str, size: tuple[int, int], made: tuple[int, int], soft: float, kernel: str = "", deep: bool = False, first: str = "") -> str:
    """A filter graph from the streams `film` (of `size`) and `maps` to [film]. `kernel`: the graphics processor does it."""
    lead = f"{film}{first + ',' if first else ''}"
    w, h = made
    if not kernel and (not soft or not maps):
        return f"{lead}scale={w}:{h}:flags=lanczos,format=yuv420p10le[film]"
    # The maps are laid over a small copy of the film itself, which gives them exactly the film's times.
    timed = (f"{lead}split[whole][copy];[copy]scale={MAP_SIZE[0]}:{MAP_SIZE[1]}:flags=fast_bilinear,format=yuv420p[copy];"
             f"{maps}setpts=PTS-STARTPTS[maps];[copy][maps]overlay=format=yuv420[maps];")
    if kernel:
        fmt = "p010le" if deep else "nv12"
        return (f"{timed}[whole]format={fmt},hwupload[whole];[maps]hwupload[maps];"
                f"[maps]split[maps][again];[whole][maps]program_opencl=source={kernel}:kernel=across:inputs=2:size={w}x{size[1]}[whole];"
                f"[whole][again]program_opencl=source={kernel}:kernel=down:inputs=2:size={w}x{h},hwdownload,format={fmt},format=yuv420p10le[film]")
    return (f"{timed}[whole]scale={w}:{h}:flags=lanczos,format=yuv420p10le,split[sharp][soft];[soft]gblur=sigma={soft}[soft];"
            f"[maps]format=yuv420p10le,scale={w}:{h}:flags=bilinear[maps];[soft][sharp][maps]maskedmerge[film]")


@lru_cache(maxsize=2)
def graphics_prepares(folder: Path, deep: bool) -> bool:
    """Whether the graphics processor really does it, tried on a picture of its own."""
    size, made = (640, 360), (480, 270)
    graph = filters("[0:v]", "[1:v]", size, made, 1.0, write_kernel(folder, size, made, 1.0), deep)
    try:
        done = subprocess.run(
            ["ffmpeg", "-v", "error", "-nostdin", *DEVICE, "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=0.5", "-f", "lavfi", "-i",
             f"color=gray:s={MAP_SIZE[0]}x{MAP_SIZE[1]}:r=10:d=0.4,format=yuv420p", "-filter_complex", graph, "-map", "[film]", "-f", "framemd5", "-"],
            cwd=folder, stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=PROBE_SEC, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    finally:
        for name in folder.glob("prepare_480_*.cl"):
            os.unlink(name)
    return done.returncode == 0 and sum(not line.startswith("#") for line in done.stdout.splitlines()) == 15
