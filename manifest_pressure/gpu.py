#!/usr/bin/env python3
"""What the graphics processor of this computer can really do, and which work it is given (GPL-3.0).

Nothing is assumed from a model name or a year. Every ability is tried out once with the very options
that will be used later, inside a time limit, and counts only if it worked. So the same code serves a
graphics processor from 2010, one that was sold yesterday, and none at all.

Two kinds of work can be handed over:

- **Reading** (decoding) the source. The standards fix every decoded pixel, so the result is the same
  film to the last byte. It is proved on the film at hand: two seconds are read both ways and compared.
- **Writing** (encoding). Much faster than the processor, but at the same size the picture is worse: by very
  little on a new graphics processor, by a lot on an old one. So it is tried on pieces of the film at hand:
  the engine writes them, the graphics processor writes them **at no more than the engine's size**, and the two
  pictures are measured. The size of the file is never given up for speed.

The engine speaks AV1, and most graphics processors do not. So the order to write is translated into what each one
understands: its format (AV1, HEVC or H.264), its maker's own commands, or the common languages Direct3D 12 and Vulkan,
which the driver turns into the machine code of any card. The parts of one film must all have one format: where the
graphics processor writes HEVC, the processor writes its own parts as HEVC too (`MATES`).

`share_work` finds what is possible, `SizeTrial` tries the writing out, `choose_writers` decides; `GpuMeter` shows the load.
"""
from __future__ import annotations

import functools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable, NamedTuple

from manifest_pressure import focus

MODES = ("auto", "both", "gpu", "cpu")  # Settings: decide by itself / share the parts / the graphics processor writes / leave it alone
PROBE_SEC = 15  # a driver that hangs must not hang the program
STALL_SEC = 180  # no progress for this long while the graphics processor works: the driver hangs
MIN_PROVED_FRAMES = 12
VAAPI_DEVICE = next((str(p) for p in sorted(Path("/dev/dri").glob("renderD*"))), "/dev/dri/renderD128")


class Encoder(NamedTuple):
    """One way of writing with the graphics processor."""

    name: str  # of the ffmpeg encoder
    codec: str  # av1, hevc or h264
    options: tuple[str, ...]  # "{q}" stands for the quality number
    pix_fmt: str
    scale: float = 1.0  # some encoders count quality to 255 instead of 51
    device: tuple[str, ...] = ()  # options that come before the input
    upload: str = ""  # last filter, when frames must be handed over by hand


# What the processor writes with, when the graphics processor cannot write AV1. Measured: ALGORITHMS.md, section 6.
MATES = {
    "hevc": Encoder("libx265", "hevc", ("-preset", "medium", "-crf", "{q}", "-x265-params", "log-level=error"), "yuv420p"),
    "h264": Encoder("libx264", "h264", ("-preset", "slow", "-crf", "{q}"), "yuv420p"),
}
# Parts of two writers in one film: each must carry its own description of the stream, or every second part is decoded wrongly.
SELF_DESCRIBED = ("-bsf:v", "dump_extra=freq=keyframe")


class Share(NamedTuple):
    """Who does what for one film."""

    encoder: Encoder | None  # None: the processor writes
    reader: str | None  # ffmpeg's name for the hardware reader; None: the processor reads
    role: str  # one short line for the user

    @property
    def used(self) -> bool:
        return self.encoder is not None or self.reader is not None


QUALITIES = (12.0, 51.0)  # the range of quality numbers, on the scale of HEVC
FIRST_QUALITY = 36.0  # only where the search begins
MAX_LOSS_DB = 1.5  # XPSNR; about 3 points of VMAF, half of what viewers begin to notice (ALGORITHMS.md, section 6)
SAMPLE_SEC = 12.0  # of film are tried out, in three places
SAMPLE_SHARE = 0.05  # but never more than this part of a film
SAMPLE_MIN_SEC = 3.0  # shorter pieces of film say too little: the processor writes
SIZE_AIM = (0.90, 0.98)  # of the engine's size: close below it, with a little room for the rest of the film
SEARCH_STEPS = 6
SHORT_SHARE = 0.5  # of a film too short for that, to find how small it can become


class Fit(NamedTuple):
    """The graphics processor's writing at the size of the engine's."""

    quality: float
    size: float  # as a part of the engine's
    loss_db: float  # how much worse the picture is; negative: better

    @property
    def good(self) -> bool:
        return self.loss_db <= MAX_LOSS_DB


class Writers(NamedTuple):
    """Who writes the parts of one film. `gpu` and `processor` both True: they share them."""

    gpu: bool
    processor: bool = True
    quality: float | None = None  # of the graphics processor
    mate: str = ""  # the processor's encoder when it is not the engine itself
    mate_quality: float | None = None
    fit: Fit | None = None

    def as_settings(self, encoder: Encoder | None) -> dict:
        """For the job's file: a paused film is continued by whoever began it."""
        if not self.gpu or encoder is None:
            return {"device": "cpu"}
        both = {"mate": self.mate or "engine", "mate_quality": self.mate_quality} if self.processor else {}
        return {"device": encoder.name, "quality": self.quality, **both}

    @classmethod
    def from_settings(cls, saved: dict, encoder: Encoder | None) -> Writers | None:
        """None: another writer began it, or the file does not say."""
        if saved.get("device") == "cpu":
            return cls(False)
        if encoder is None or saved.get("device") != encoder.name or "quality" not in saved:
            return None
        mate = saved.get("mate")
        return cls(True, mate is not None, saved["quality"], mate if mate not in (None, "engine") else "", saved.get("mate_quality"))


_NVENC = ("-rc", "vbr", "-cq", "{q}", "-b:v", "0", "-forced-idr", "1")
_NVENC_FINE = ("-preset", "p7", "-tune", "hq", "-multipass", "fullres", "-spatial-aq", "1", "-rc-lookahead", "32")
_QSV = ("-preset", "veryslow", "-global_quality", "{q}", "-forced_idr", "1")
_QSV_FINE = ("-extbrc", "1", "-look_ahead_depth", "40")
_AMF = ("-quality", "quality", "-rc", "cqp", "-qp_i", "{q}", "-qp_p", "{q}", "-forced_idr", "1")
_AMF_FINE = ("-usage", "high_quality", "-rc", "qvbr", "-qvbr_quality_level", "{q}", "-forced_idr", "1")


def _candidates() -> list[Encoder]:
    """Every way worth trying, best first: the newest format, then the finest options, then plain ones."""
    found = []
    for codec in ("av1", "hevc", "h264"):
        pix = "p010le" if codec == "av1" else "nv12"
        found += [
            Encoder(f"{codec}_nvenc", codec, _NVENC_FINE + _NVENC, pix),
            Encoder(f"{codec}_nvenc", codec, _NVENC, pix),
            Encoder(f"{codec}_qsv", codec, _QSV + _QSV_FINE, pix),
            Encoder(f"{codec}_qsv", codec, _QSV, pix),
            Encoder(f"{codec}_amf", codec, _AMF_FINE, pix),
            Encoder(f"{codec}_amf", codec, _AMF, pix, 5.0 if codec == "av1" else 1.0),
            Encoder(f"{codec}_vaapi", codec, ("-rc_mode", "CQP", "-global_quality", "{q}"), "", 5.0 if codec == "av1" else 1.0,
                    ("-vaapi_device", VAAPI_DEVICE), f"format={pix.replace('le', '')},hwupload"),
            # Apple counts quality upwards to 100.
            Encoder(f"{codec}_videotoolbox", codec, ("-q:v", "{q}"), pix, -1.0),
            # The two languages every maker's driver translates for its own card.
            Encoder(f"{codec}_d3d12va", codec, ("-rc_mode", "CQP", "-qp", "{q}"), "", 1.0,
                    ("-init_hw_device", "d3d12va=gp", "-filter_hw_device", "gp"), f"format={pix.replace('le', '')},hwupload"),
            Encoder(f"{codec}_vulkan", codec, ("-rc_mode", "cqp", "-qp", "{q}"), "", 5.0 if codec == "av1" else 1.0,
                    ("-init_hw_device", "vulkan=gp", "-filter_hw_device", "gp"), f"format={pix.replace('le', '')},hwupload"),
        ]
    return found


_VENDORS = {"nvenc": ("nvidia",), "qsv": ("intel",), "amf": ("amd", "radeon", "ati "), "videotoolbox": ("apple",)}


def _worth_trying(encoder: Encoder, adapters: tuple[str, ...]) -> bool:
    """Skip another maker's encoders. With no known adapter everything is tried."""
    kind = encoder.name.split("_")[1]
    if kind == "vaapi":
        return sys.platform.startswith("linux") and Path(VAAPI_DEVICE).exists()
    if kind == "videotoolbox" and sys.platform != "darwin" or kind == "d3d12va" and os.name != "nt":
        return False
    makers = _VENDORS.get(kind)  # None: made for all of them
    return makers is None or not adapters or any(word in f"{name} ".lower() for name in adapters for word in makers)


def _writes_film(cmd: list[str]) -> bool:
    """Whether ffmpeg ends well AND hands over a film. Its word alone is not enough: it also ends well when it does nothing."""
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=PROBE_SEC, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return res.returncode == 0 and len(res.stdout) > 1000


def encoder_args(encoder: Encoder, quality: float, keyframe_every: int) -> list[str]:
    q = 100 - 1.6 * quality if encoder.scale < 0 else quality * encoder.scale
    options = [o.replace("{q}", str(max(1, round(q)))) for o in encoder.options]
    tag = ["-tag:v", "hvc1"] if encoder.codec == "hevc" else []  # what Apple players and Windows look for
    pix = ["-pix_fmt", encoder.pix_fmt] if encoder.pix_fmt else []
    return ["-c:v", encoder.name, *options, *pix, "-g", str(keyframe_every), *tag]


@functools.lru_cache(maxsize=1)
def adapters() -> tuple[str, ...]:
    """Names of the graphics processors, as the system reports them. Empty when it does not say."""
    names: list[str] = []
    try:
        if os.name == "nt":
            names = _windows_adapters()
        elif sys.platform == "darwin":
            text = subprocess.run(["system_profiler", "SPDisplaysDataType"], capture_output=True, text=True, timeout=PROBE_SEC, check=False).stdout
            names = re.findall(r"Chipset Model: (.+)", text)
        else:
            names = _linux_adapters()
    except (OSError, subprocess.SubprocessError):
        pass
    return tuple(dict.fromkeys(n.strip() for n in names if n.strip()))


def _linux_adapters() -> list[str]:
    """`nvidia-smi` or `lspci` where they exist; otherwise the maker, from the kernel (a container has neither)."""
    for cmd, pattern in ((["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], r"(?m)^(?:NVIDIA )?(.+)$"),
                         (["lspci"], r"(?:VGA compatible controller|3D controller|Display controller): (.+)")):
        if shutil.which(cmd[0]):
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=PROBE_SEC, check=False)
            names = re.findall(pattern, res.stdout) if res.returncode == 0 else []
            if names:
                return [f"NVIDIA {n}" for n in names] if cmd[0] == "nvidia-smi" else names
    makers = {"0x10de": "NVIDIA", "0x8086": "Intel", "0x1002": "AMD"}
    ids = [p.read_text().strip() for p in sorted(Path("/sys/class/drm").glob("renderD*/device/vendor"))]
    return [f"{makers[i]} graphics processor" for i in ids if i in makers]


def _windows_adapters() -> list[str]:
    import ctypes
    from ctypes import wintypes

    class Device(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32), ("DeviceString", wintypes.WCHAR * 128),
                    ("StateFlags", wintypes.DWORD), ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128)]

    names, i = [], 0
    while True:
        device = Device()
        device.cb = ctypes.sizeof(device)
        if not ctypes.windll.user32.EnumDisplayDevicesW(None, i, ctypes.byref(device), 0):
            return names
        if not device.StateFlags & 0x8:  # a mirroring driver, not a graphics processor
            names.append(device.DeviceString)
        i += 1


def short_name() -> str:
    """One readable name for the screen."""
    names = adapters()
    if not names:
        return "no graphics processor found"
    name = re.sub(r"\((R|TM|r|tm)\)|Corporation|\[|\]|\(rev .*\)", "", names[0])
    name = re.sub(r"\s+", " ", name).strip()
    return name + (f" + {len(names) - 1} more" if len(names) > 1 else "")


@functools.lru_cache(maxsize=1)
def find_encoder() -> Encoder | None:
    """The best way this graphics processor can write a film, proved by writing a few frames."""
    try:
        known = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=PROBE_SEC, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    for encoder in _candidates():
        if f" {encoder.name} " not in known or not _worth_trying(encoder, adapters()):
            continue
        # 640x360, because several encoders refuse very small pictures although they work.
        upload = ["-vf", encoder.upload] if encoder.upload else []
        if _writes_film(["ffmpeg", "-v", "error", *encoder.device, "-f", "lavfi", "-i", "testsrc2=s=640x360:d=0.4", *upload,
                      *encoder_args(encoder, 30, 300), "-force_key_frames", "0.2", "-f", "matroska", "pipe:1"]):
            return encoder
    return None


# --- Reading ---

# name -> (format that keeps the frames on the graphics processor)
_READERS = {"nt": (("d3d11va", "d3d11"), ("dxva2", "dxva2_vld")), "darwin": (("videotoolbox", "videotoolbox_vld"),),
            "linux": (("cuda", "cuda"), ("vaapi", "vaapi"))}


def _system() -> str:
    return "nt" if os.name == "nt" else "darwin" if sys.platform == "darwin" else "linux"


def reader_args(reader: str) -> list[str]:
    """Options before the input. Strict: if the graphics processor cannot read, ffmpeg stops at once.

    Left to itself ffmpeg either falls back without a word, or (AV1) tries every frame in vain for minutes.
    """
    surface = dict(pair for pairs in _READERS.values() for pair in pairs)[reader]
    return ["-xerror", "-hwaccel", reader, "-hwaccel_output_format", surface]


def reader_filter(pix_fmt: str) -> str:
    """First filter: bring the frame back to memory, in the source's own pixel format."""
    return f"hwdownload,format={'p010le' if '10' in pix_fmt else 'nv12'},format={pix_fmt}"


def _read_hash(src: Path, start: float, before: list[str], filters: str) -> tuple[str, int]:
    """Checksum of two seconds of pictures, and how many there were."""
    try:
        res = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *before, "-ss", f"{start:.3f}", "-t", "2", "-i", str(src), "-map", "0:v:0", "-an", "-sn",
                              "-vf", filters, "-fps_mode", "passthrough", "-f", "framemd5", "-"], capture_output=True, text=True, timeout=PROBE_SEC, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "", 0
    frames = [ln.rsplit(",", 1)[-1].strip() for ln in res.stdout.splitlines() if ln and not ln.startswith("#")]
    return ("|".join(frames), len(frames)) if res.returncode == 0 else ("", 0)


def find_reader(src: Path, duration: float, pix_fmt: str) -> str | None:
    """The hardware reader that gives exactly the processor's pictures for this very film, or None."""
    if pix_fmt not in ("yuv420p", "yuv420p10le"):
        return None  # hardware readers are made for these two
    start = max(0.0, duration / 2 - 1)
    proved = None
    for reader, _surface in _READERS[_system()]:
        found, count = _read_hash(src, start, reader_args(reader), reader_filter(pix_fmt))
        if count == 0:
            continue
        if proved is None:
            proved = _read_hash(src, start, [], f"format={pix_fmt}")[0]
        if count >= min(MIN_PROVED_FRAMES, duration) and found == proved:
            return reader
    return None


# --- Who does what ---

LABELS = {"hevc": "HEVC", "h264": "H.264", "av1": "AV1", "vp9": "VP9", "vp8": "VP8"}


def share_work(mode: str, src: Path, duration: float, codec: str, pix_fmt: str) -> Share:
    """What the graphics processor can do for one film.

    It reads whenever it can, because that costs nothing. A writer in the result is only a candidate:
    `SizeTrial` must still find a quality that keeps to the engine's size.
    "auto" leaves H.264 out: at the size of AV1 its picture is always much worse, so the trial would be wasted.
    "both" and "gpu" take whatever there is. "cpu" leaves the graphics processor alone.
    """
    if mode == "cpu":
        return Share(None, None, "rests (Settings)")
    encoder = find_encoder()
    if not adapters() and encoder is None:
        return Share(None, None, "none found")
    if mode == "auto" and encoder is not None and encoder.codec == "h264":
        encoder = None
    reader = find_reader(src, duration, pix_fmt)
    return Share(encoder, reader, role_of(encoder, reader, codec))


def role_of(encoder: Encoder | None, reader: str | None, codec: str) -> str:
    """What the screen says about the graphics processor, in a few words."""
    label = LABELS.get(codec, codec.upper())
    if encoder is not None:
        return f"{'reads and ' if reader else ''}writes {LABELS[encoder.codec]}"
    return f"reads the source ({label})" if reader else "rests"


def why_not(encoder: Encoder | None, duration: float, fit: Fit | None) -> str:
    """Why the graphics processor does not write this film, for the screen."""
    if encoder is None:
        return "The graphics processor cannot write a small file: the processor writes"
    if not sample_pieces(duration):
        return "This film is too short for a trial: the processor writes"
    if fit is None:
        return "The graphics processor failed the trial on this film: the processor writes"
    return f"At this file size the picture of the graphics processor would be clearly worse ({fit.loss_db:.1f} decibels): the processor writes"


def choose_writers(mode: str, encoder: Encoder, try_out: Callable[[Encoder], Fit | None]) -> Writers:
    """Who writes, after the trial. Automatic: everyone whose picture keeps up with the engine's at its size."""
    fit = try_out(encoder)
    if fit is None or (mode == "auto" and not fit.good):
        return Writers(False, fit=fit)
    alone = Writers(True, False, fit.quality, fit=fit)
    if mode == "gpu":
        return alone
    if encoder.codec == "av1":  # the engine's own format
        return alone._replace(processor=True)
    mate = MATES[encoder.codec]
    mate_fit = try_out(mate)
    if mate_fit is None or (mode == "auto" and not mate_fit.good):
        return alone
    return alone._replace(processor=True, mate=mate.name, mate_quality=mate_fit.quality)


def better_left(rest_sec: float, part_sec: float, own_pace: float, other_pace: float) -> bool:
    """Whether the slower of two writers should leave the last parts to the faster one, who is done with all of
    them before the slower one would finish a single part. Paces in seconds of film per second; 0: not known yet."""
    return 0 < own_pace < other_pace and rest_sec / other_pace < part_sec / own_pace


def sample_pieces(duration: float, share: float = 0.0) -> list[tuple[float, float]]:
    """(start, length) of the pieces of film to try out. Empty when the film is too short to be worth it."""
    total = min(SAMPLE_SEC, duration * (share or SAMPLE_SHARE))
    if total < SAMPLE_MIN_SEC:
        return []
    return [(duration * at, total / 3) for at in (0.2, 0.5, 0.8)]


def _pieces_input(src: Path, pieces: list[tuple[float, float]], filters: str) -> tuple[list[str], str]:
    """ffmpeg's inputs, and the filters that make one film [film] of the pieces."""
    inputs = [arg for start, length in pieces for arg in ("-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(src))]
    joined = "".join(f"[{i}:v:0]" for i in range(len(pieces))) + f"concat=n={len(pieces)}"
    return inputs, f"{joined}{',' + filters if filters else ''}[film]"


def _trial(cmd: list[str], limit: float | None, folder: Path | None = None) -> str | None:
    """Run ffmpeg. What it said, or None if it failed or took too long."""
    try:
        res = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                             encoding="utf-8", errors="replace", timeout=limit, check=False, cwd=folder)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stderr if res.returncode == 0 else None


class SizeTrial:
    """Write three short pieces of this film, to know before the work how large it will be and how it will look.

    `smallest` finds the way of writing that makes the film as small as it should be. `try_out` then gives the quality number
    with which another writer stays just below the engine's size, and how much worse its picture is. None: it failed,
    cannot get that small, or there is nothing to compare with."""

    def __init__(self, src: Path, duration: float, filters: list[str], engine_args: list[str], keyframe_every: int, work_dir: Path,
                 tell: Callable[[str], None] = lambda _text: None) -> None:
        self.src, self.duration, self.filters = src.resolve(), duration, ",".join(filters)
        self.engine_args, self.keyframe_every, self.tell = engine_args, keyframe_every, tell
        self.work_dir = work_dir.resolve()
        self.by_engine, self.made, self.best = (self.work_dir / f"trial_{name}.mkv" for name in ("engine", "other", "best"))
        self.scores, self.maps = self.work_dir / "trial_scores.json", self.work_dir / "trial_maps.mkv"
        self.target, self.wanted = 0, None  # size and picture of the engine
        self.device: tuple[str, ...] = ()  # with which the pictures are prepared
        self.pays = bool(sample_pieces(duration))  # the trial of another writer
        self._take(sample_pieces(duration))

    def _take(self, pieces: list[tuple[float, float]]) -> None:
        self.pieces = pieces
        if pieces:
            self.inputs, self.graph = _pieces_input(self.src, pieces, self.filters)
            self.by_processor = self.graph  # for a writer that brings a device of its own
            self.joins = ",".join(f"{pieces[0][1] * i:.3f}" for i in range(1, len(pieces)))

    def __enter__(self) -> SizeTrial:
        return self

    def __exit__(self, *_exc: object) -> None:
        for path in (self.by_engine, self.made, self.best, self.scores, self.maps, *self.work_dir.glob("prepare_*.cl")):
            path.unlink(missing_ok=True)

    def _seen(self, made: Path, size: tuple[int, int]) -> float | None:
        """VMAF: how close to the source a viewer finds it, 0 to 100. None: this ffmpeg cannot measure it."""
        same = f"scale={size[0]}:{size[1]}:flags=bicubic,settb=1/1000,setpts=N*40,format=yuv420p10le"
        inputs, film = _pieces_input(self.src, self.pieces, self.filters)
        self.scores.unlink(missing_ok=True)
        # The file is named without its folder: the colon of a Windows drive would end the option.
        _trial(["ffmpeg", "-y", "-nostdin", *inputs, "-i", str(made), "-filter_complex",
                f"{film};[film]{same}[a];[{len(self.pieces)}:v:0]{same}[b];"
                f"[b][a]libvmaf=n_threads={os.cpu_count() or 1}:n_subsample=5:log_fmt=json:log_path={self.scores.name}", "-f", "null", os.devnull], None, self.work_dir)
        try:
            return float(json.loads(self.scores.read_text(encoding="utf-8"))["pooled_metrics"]["vmaf"]["mean"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def smallest(self, looks: list[focus.Look], size: tuple[int, int], rate: float, goal: float, engine_args: Callable[[focus.Look], list[str]],
                 graphics: bool = False, deep: bool = False) -> focus.Look:
        """The first of `looks` (from the largest file to the smallest) that needs no more than `rate` bytes for a second of film
        and is not better than `goal`, beyond which no eye sees a gain. The last one when none is that small."""
        if not self.pieces:
            self._take(sample_pieces(self.duration, SHORT_SHARE))
        if not self.pieces:
            return looks[0]
        count, seconds = len(self.pieces), sum(length for _, length in self.pieces)
        film, joined = "".join(f"[{i}:v:0]" for i in range(count)), f"concat=n={count}{',' + self.filters if self.filters else ''}"
        self.tell("what does the eye rest on?")
        if focus.write_maps(self.inputs, self.maps, seconds, f"{film}concat=n={count},"):
            self.inputs = [*self.inputs, "-i", str(self.maps)]
            maps = f"[{count}:v:0]"
        else:
            maps = ""
        compared = focus.Look(1080, 0, 0.0).size(*size)

        def prepare(look: focus.Look) -> None:
            made = look.size(*size)
            self.by_processor = focus.filters(film, maps, size, made, look.soft, first=joined)
            self.graph, self.device = self.by_processor, ()
            if graphics and maps:
                self.graph = focus.filters(film, maps, size, made, look.soft, focus.write_kernel(self.work_dir, size, made, look.soft), deep, joined)
                self.device = focus.DEVICE
            self.engine_args = engine_args(look)

        def more(look: focus.Look, out: Path, attempt: int) -> bool:
            """Whether the film should be made smaller than this."""
            self.tell(f"how small can it become, attempt {attempt}")
            prepare(look)
            made = self._write(self.engine_args, out, STALL_SEC if self.device else None)
            return not made or made > rate * seconds or (self._seen(out, compared) or 0.0) >= goal

        low, high, attempt = 0, len(looks) - 1, 0
        while low < high:
            middle, attempt = (low + high) // 2, attempt + 1
            if more(looks[middle], self.made, attempt):
                low = middle + 1
            else:
                high = middle
                self.made.replace(self.by_engine)
                self.target = self.by_engine.stat().st_size
        prepare(looks[low])
        if low == len(looks) - 1:
            self.target = 0  # never tried: `try_out` writes it, if it is needed
        return looks[low]

    def _score(self, made: Path) -> float | None:
        # Both against the same prepared pictures, numbered afresh: rounded times would pair the wrong ones.
        same = "settb=1/1000,setpts=N*40,format=yuv420p10le"
        said = _trial(["ffmpeg", "-y", "-nostdin", *self.device, *self.inputs, "-i", str(made), "-filter_complex",
                       f"{self.graph};[film]{same}[a];[{self.inputs.count('-i')}:v:0]{same}[b];[b][a]xpsnr", "-f", "null", os.devnull], None, self.work_dir)
        found = re.search(r"XPSNR\s+y:\s*([\d.]+|inf)", said or "")
        return min(100.0, float(found[1])) if found else None

    def _write(self, args: list[str], out: Path, limit: float | None, device: tuple[str, ...] = (), upload: str = "") -> int:
        graph = self.by_processor if device else self.graph
        last = f"{graph};[film]{upload}[out]" if upload else graph
        done = _trial(["ffmpeg", "-y", "-v", "error", "-nostdin", *(device or self.device), *self.inputs, "-filter_complex", last,
                       "-map", "[out]" if upload else "[film]", *args, "-force_key_frames", self.joins, str(out)], limit, self.work_dir)
        return out.stat().st_size if done is not None and out.exists() else 0

    def try_out(self, encoder: Encoder) -> Fit | None:
        if not self.pays:
            return None
        if not self.target:
            self.tell("the engine writes three short pieces")
            self.target = self._write(self.engine_args, self.by_engine, None)
        if self.wanted is None:
            self.wanted = self._score(self.by_engine) if self.target else None
        if self.wanted is None:
            return None
        by_processor = encoder in MATES.values()
        who, limit = ("the processor", None) if by_processor else ("the graphics processor", STALL_SEC)
        quality, best = FIRST_QUALITY, None
        too_large, small_enough = QUALITIES[0], QUALITIES[1]  # the range still open
        tried: set[tuple[str, ...]] = set()
        for step in range(SEARCH_STEPS):
            args = encoder_args(encoder, quality, self.keyframe_every)
            if tuple(args) in tried and best is None:  # encoders count in whole numbers: one step smaller
                quality += 1
                args = encoder_args(encoder, quality, self.keyframe_every)
            if tuple(args) in tried:
                break
            tried.add(tuple(args))
            self.tell(f"{who} writes them as {LABELS[encoder.codec]} at the same size, attempt {step + 1}")
            size = self._write(args, self.made, limit, encoder.device, encoder.upload)
            if not size:
                return None
            ratio = size / self.target
            if ratio <= SIZE_AIM[1]:
                small_enough = quality
                if best is None or ratio > best[1]:
                    best = (quality, ratio)
                    self.made.replace(self.best)
                if ratio >= SIZE_AIM[0]:
                    break
            else:
                too_large = quality
            # Files halve about every 6 numbers. A guess outside the open range is replaced by its middle.
            guess = min(max(quality + 6 * math.log2(ratio / (sum(SIZE_AIM) / 2)), QUALITIES[0]), QUALITIES[1])
            if (guess <= too_large and too_large != QUALITIES[0]) or (guess >= small_enough and small_enough != QUALITIES[1]):
                guess = (too_large + small_enough) / 2
            quality = guess
        if best is None:
            return None
        got = self._score(self.best)
        return Fit(round(best[0], 2), best[1], self.wanted - got) if got is not None else None


# --- How busy it is ---

class GpuMeter:
    """Load of the graphics processor in percent, as the Windows Task Manager shows it.

    Windows: the system's own counters, for any maker. Linux: the AMD driver's file, or nvidia-smi. macOS:
    ioreg. Where nothing reports it, `read` returns None and the screen says so.
    """

    def __init__(self) -> None:
        self._last: tuple[float, float | None] = (0.0, None)
        self._source = None
        for make in (_WindowsCounters, _command_meter):
            try:
                self._source = make()
            except (OSError, AttributeError, ValueError):
                continue
            if self._source is not None:
                break

    def read(self) -> float | None:
        if self._source is None:
            return None
        when, value = self._last
        if time.monotonic() - when >= 1.0:
            try:
                value = self._source()
            except (OSError, ValueError, subprocess.SubprocessError):
                value = None
            self._last = (time.monotonic(), value)
        return value


def busiest_engine(samples: list[tuple[str, float]]) -> float:
    """Counter instances (one per process and engine) -> load of the busiest engine, 0 to 100."""
    totals: dict[str, float] = defaultdict(float)
    for name, value in samples:
        totals[name.partition("_luid_")[2]] += value
    return min(100.0, max(totals.values(), default=0.0))


def _command_meter():
    """A reader for Linux and macOS, or None."""
    if sys.platform == "darwin":
        return lambda: _number(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"], r'"Device Utilization %"=(\d+)')
    files = sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent"))
    if files:
        return lambda: float(files[0].read_text().strip())
    if shutil.which("nvidia-smi"):
        return lambda: _number(["nvidia-smi", "--query-gpu=utilization.gpu,utilization.encoder,utilization.decoder", "--format=csv,noheader,nounits"], r"(\d+)")
    return None


def _number(cmd: list[str], pattern: str) -> float | None:
    """The largest number the pattern finds in what a command prints."""
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=3, check=False).stdout
    return max((float(n) for n in re.findall(pattern, out)), default=None)


class _WindowsCounters:
    """`\\GPU Engine(*)\\Utilization Percentage`, read without starting another program."""

    _DOUBLE, _MORE_DATA = 0x200, 0x800007D2

    def __init__(self) -> None:
        import ctypes  # (windll exists on Windows only: elsewhere this raises AttributeError)
        from ctypes import wintypes

        class Value(ctypes.Structure):
            _fields_ = [("status", wintypes.DWORD), ("number", ctypes.c_double)]

        class Item(ctypes.Structure):
            _fields_ = [("name", wintypes.LPWSTR), ("value", Value)]

        self._ctypes, self._Item, self._pdh = ctypes, Item, ctypes.windll.pdh
        self._query, self._counter = ctypes.c_void_p(), ctypes.c_void_p()
        if self._pdh.PdhOpenQueryW(None, None, ctypes.byref(self._query)):
            raise OSError("no performance counters")
        if self._pdh.PdhAddEnglishCounterW(self._query, r"\GPU Engine(*)\Utilization Percentage", None, ctypes.byref(self._counter)):
            raise OSError("this Windows has no counters for the graphics processor")
        self._pdh.PdhCollectQueryData(self._query)

    def __call__(self) -> float | None:
        ct = self._ctypes
        self._pdh.PdhCollectQueryData(self._query)
        size, count = ct.c_ulong(0), ct.c_ulong(0)
        ask = self._pdh.PdhGetFormattedCounterArrayW
        status = ask(self._counter, self._DOUBLE, ct.byref(size), ct.byref(count), None)
        if status & 0xFFFFFFFF != self._MORE_DATA:
            return None
        room = ct.create_string_buffer(size.value)
        if ask(self._counter, self._DOUBLE, ct.byref(size), ct.byref(count), room):
            return None
        items = ct.cast(room, ct.POINTER(self._Item))
        return busiest_engine([(items[i].name, items[i].value.number) for i in range(count.value) if items[i].value.status in (0, 1)])
