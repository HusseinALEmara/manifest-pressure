#!/usr/bin/env python3
"""ManifestPlayer — Self-contained player for Manifest Pressure (GPL-3.0).

- Runs inside ~/.manifest_pressure/venv with the portable ffmpeg, so Windows needs no AV1 codec.
- Plays picture and sound; the sound is the clock, so the two stay together.
- Where the compressor dropped frames (engines 8 and 9), it paints them back (see painter.py). The
  file says how many are missing in each place (see gaps.py). Any other player freezes the previous
  frame there. A slow computer paints a smaller picture; if that is still not in time, the painted
  frame is skipped and the film keeps its pace.
- `--restore` writes a whole film again, every frame and full size, for any other player.
- `--verify-only` decodes and paints without a window; `--register` adds it to "Open with".
"""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from manifest_pressure import bootstrap, gaps, scenes

BIN_DIR = Path.home() / ".manifest_pressure" / "bin"
BUFFERED_FRAMES = 12


def ensure_local_bin_on_path() -> None:
    if BIN_DIR.exists():
        os.environ["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")


def probe_video_info(video_path: Path) -> tuple[int, int, float, float]:
    """Return (width, height, fps, duration) using portable ffprobe."""
    ensure_local_bin_on_path()
    try:
        out = subprocess.check_output(
            [
                "ffprobe", "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height,r_frame_rate",
                "-show_entries", "format=duration",
                "-of", "json", str(video_path),
            ],
            text=True,
        )
        data = json.loads(out)
        st = data["streams"][0]
        w = int(st.get("width", 640))
        h = int(st.get("height", 360))
        fr = str(st.get("r_frame_rate", "30/1"))
        num, den = (fr.split("/") + ["1"])[:2]
        fps = float(num) / max(1.0, float(den))
        dur = float(data.get("format", {}).get("duration", 0.0))
        return w, h, fps, dur
    except Exception:
        return 640, 360, 30.0, 0.0


def register_windows_file_association() -> bool:
    """Register ManifestPlayer under HKCU for .mkv files (no admin rights required)."""
    if os.name != "nt":
        print("[INFO] File association registration is only needed on Windows.")
        return False
    try:
        import winreg
        exe_cmd = f'"{sys.executable}" -m manifest_pressure.player "%1"'
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Classes\ManifestPlayer.mkv\shell\open\command") as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, exe_cmd)
        for ext in (".mkv", ".mp4"):
            with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\{ext}\OpenWithProgids") as k:
                winreg.SetValueEx(k, "ManifestPlayer.mkv", 0, winreg.REG_SZ, "")
        print("[OK] Registered ManifestPlayer for .mp4 and .mkv files in Windows 'Open with' (HKCU).")
        return True
    except Exception as exc:
        print(f"[WARN] Could not register file association: {exc}", file=sys.stderr)
        return False


def decoded_frames(video_path: Path, width: int, height: int, start: float = 0.0) -> Iterator:
    """(number, time, I420 picture) for every frame that is really in the file, from `start` on."""
    import numpy as np

    times = [(n, t) for n, t in enumerate(scenes.frame_times(video_path)) if t >= start - 0.001]
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, start - 0.001):.3f}", "-i", str(video_path), "-map", "0:v:0",
           "-vf", f"scale={width}:{height}", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-fps_mode", "passthrough", "pipe:1"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    size = width * height * 3 // 2
    try:
        for n, t in times:
            raw = proc.stdout.read(size)
            if len(raw) < size:
                return
            yield n, t, np.frombuffer(raw, np.uint8).reshape(height * 3 // 2, width)
    finally:
        proc.kill()
        proc.wait()


def with_painted_frames(frames: Iterator, width: int, height: int, fps: float, missing: list[int] | None = None,
                        hurry=lambda _t: False, quick: bool = False) -> Iterator:
    """(time, picture, painted) in order, with the dropped frames drawn in.

    `missing` holds how many frames were dropped after each kept one; files from before 8.2 have no such
    list, and there the time stamps tell. `hurry(t)` True skips the frame at `t`.
    """
    from manifest_pressure.painter import Painter, missing_moments

    painter = Painter(width, height, quick=quick)
    before = None
    for n, t1, frame in frames:
        if before is not None:
            before_n, t0, earlier = before
            if missing is None:
                moments = missing_moments(t0, t1, 1.0 / fps)
            else:
                count = missing[before_n]
                moments = [k / (count + 1) for k in range(1, count + 1)]
            times = [(t0 + (t1 - t0) * m, m) for m in moments]
            if times and not hurry(times[-1][0]):
                motion = painter.motion(earlier, frame)
                # With a list, the compressor has tried this very drawing and found it good.
                if missing is not None or motion.can_paint:
                    for at, m in times:
                        if not hurry(at):
                            yield at, painter.paint(earlier, frame, motion, m), True
        yield t1, frame, False
        before = (n, t1, frame)


def read_plan(video_path: Path) -> gaps.Gaps | None:
    """The file's list of gaps, if it fits the frames that are in the file."""
    plan = gaps.read_gaps(video_path)
    if plan is not None and len(plan.missing) != len(scenes.frame_times(video_path)):
        return None  # cut or edited by another tool
    return plan


def even(side: float) -> int:
    return max(64, int(side) // 2 * 2)


def verify_playback_headless(video_path: Path, max_frames: int = 120) -> int:
    """Decode and paint the beginning of the file without a window."""
    w, h, fps, dur = probe_video_info(video_path)
    w, h, plan = even(w), even(h), read_plan(video_path)
    decoded = painted = 0
    for _t, _frame, is_painted in with_painted_frames(decoded_frames(video_path, w, h), w, h, fps, plan and plan.missing):
        painted += is_painted
        decoded += not is_painted
        if decoded >= max_frames:
            break
    print(f"[OK] ManifestPlayer verified: {video_path.name} | {w}x{h} @ {fps:.1f}fps | dur={dur:.2f}s | "
          f"decoded={decoded} frames | painted={painted} frames | gap list: {'yes' if plan else 'no'}")
    return 0 if decoded > 0 else 1


def restore(video_path: Path, out: Path) -> int:
    """Write the film with all its frames, at its first size and speed. Returns the number of frames."""
    w, h, fps, dur = probe_video_info(video_path)
    plan = read_plan(video_path)
    full_w, full_h, rate = w, h, f"{fps:.6f}"
    if plan is not None:
        full_w, full_h = plan.width, plan.height
        if (full_w > full_h) != (w > h):  # filmed upright: the stored size is the one before turning
            full_w, full_h = full_h, full_w
        fps, rate = float(plan.rate), f"{plan.rate.numerator}/{plan.rate.denominator}"
    w, h = even(w), even(h)
    part = out.with_name(f"{out.stem}.part{out.suffix}")
    encoder = subprocess.Popen(
        ["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}", "-r", rate, "-i", "pipe:0",
         "-i", str(video_path), "-map", "0:v:0", "-map", "1:a?", "-vf", f"scale={even(full_w)}:{even(full_h)}:flags=lanczos",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "17", "-pix_fmt", "yuv420p", "-c:a", "copy", str(part)],
        stdin=subprocess.PIPE)
    written, last, shown = 0, None, time.monotonic()
    try:
        for t, frame, _painted in with_painted_frames(decoded_frames(video_path, w, h), w, h, fps, plan and plan.missing):
            place = round(t * fps)  # a steady rate: a real pause in the source becomes a repeated picture
            while written < place:
                encoder.stdin.write((frame if last is None else last).tobytes())
                written += 1
            if written == place:
                encoder.stdin.write(frame.tobytes())
                written += 1
            last = frame
            if time.monotonic() - shown > 2:
                shown = time.monotonic()
                print(f"\r[RESTORE] {100 * t / max(dur, 0.001):5.1f}%", end="", flush=True)
        encoder.stdin.close()
        if encoder.wait() != 0 or not written:
            raise RuntimeError("ffmpeg could not write the film")
        os.replace(part, out)  # never half a film under the final name
    except (OSError, RuntimeError, KeyboardInterrupt):
        encoder.kill()
        encoder.wait()
        part.unlink(missing_ok=True)
        raise
    return written


class Sound:
    """ffplay without a window. Its own clock tells the picture where the film is."""

    _CLOCK = re.compile(rb"\s(\d+\.\d+)\s+M-A:")

    def __init__(self, video_path: Path, start: float) -> None:
        self._at = (start, time.monotonic())
        self.ticking = threading.Event()
        self._start = start
        self._proc = self._decoder = None
        if shutil.which("ffplay") and has_sound(video_path):
            # ffmpeg finds the exact place; ffplay's own -ss falls back to the reference frame before it.
            self._decoder = subprocess.Popen(
                ["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-i", str(video_path), "-map", "0:a:0", "-f", "wav", "pipe:1"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            self._proc = subprocess.Popen(
                ["ffplay", "-nodisp", "-autoexit", "-stats", "-i", "pipe:0"],
                stdin=self._decoder.stdout, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            self._decoder.stdout.close()  # ffplay holds the pipe now
            threading.Thread(target=self._listen, daemon=True).start()
            self.ticking.wait(timeout=3.0)  # the film starts together with its sound
            if not self.ticking.is_set():
                self._at = (start, time.monotonic())

    def _listen(self) -> None:
        tail = b""
        while chunk := self._proc.stderr.read1(256):
            tail = (tail + chunk)[-512:]
            found = self._CLOCK.findall(tail)
            if found and float(found[-1]) > 0:
                self._at = (self._start + float(found[-1]), time.monotonic())
                self.ticking.set()

    def now(self) -> float:
        at, since = self._at
        return at + time.monotonic() - since

    def stop(self) -> None:
        for proc in (self._proc, self._decoder):
            if proc is not None:
                proc.kill()
                proc.wait()


def has_sound(video_path: Path) -> bool:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries", "stream=index", "-of", "csv=p=0", str(video_path)],
                         capture_output=True, text=True, check=False).stdout
    return bool(out.strip())


def play_interactive(video_path: Path) -> None:
    """Play with sound. Space pauses, Q or Esc quits."""
    position = 0.0
    print(f"ManifestPlayer: {video_path.name}")
    print("Controls: [Space] Pause/Play  |  [Q / Esc] Quit")
    while position is not None:
        position = _play_from(video_path, position)


def playing_size(width: int, height: int, fps: float) -> tuple[int, int]:
    """The largest picture this computer can paint in time, found by painting one."""
    import numpy as np

    from manifest_pressure.painter import Painter

    blank = np.zeros((height * 3 // 2, width), np.uint8)
    painter = Painter(width, height, quick=True)
    motion = painter.motion(blank, blank)
    spent = []
    for _ in range(3):
        since = time.perf_counter()
        painter.paint(blank, blank, motion, 0.5)
        spent.append(time.perf_counter() - since)
    # Work grows with the area; a fifth of the time is left for decoding and the window.
    scale = min(1.0, max(0.4, (0.8 / fps / min(spent)) ** 0.5))
    return even(width * scale), even(height * scale)


def _play_from(video_path: Path, start: float) -> float | None:
    """Play until the end or a pause. Returns where to go on from, or None to close."""
    import cv2

    w, h, fps, _dur = probe_video_info(video_path)
    plan = read_plan(video_path)
    if plan is not None:
        fps = float(plan.rate)
    w, h = playing_size(even(w), even(h), fps)
    win = "ManifestPlayer"
    cv2.namedWindow(win, cv2.WINDOW_NORMAL)
    ready: queue.Queue = queue.Queue(maxsize=BUFFERED_FRAMES)
    closing = threading.Event()
    sound: Sound | None = None

    def hurry(t: float) -> bool:
        return sound is not None and t < sound.now()

    def hand_over(item) -> bool:
        while not closing.is_set():
            try:
                ready.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def prepare() -> None:
        source = decoded_frames(video_path, w, h, start)
        try:
            for item in with_painted_frames(source, w, h, fps, plan and plan.missing, hurry, quick=True):
                if not hand_over(item):
                    return
        finally:
            source.close()
            hand_over(None)

    worker = threading.Thread(target=prepare, daemon=True)
    worker.start()
    try:
        item = ready.get()
        sound = Sound(video_path, start)
        while item is not None:
            t, frame, _painted = item
            wait_ms = int((t - sound.now()) * 1000)
            if wait_ms > -100:  # more than 0.1 s late: drop it and catch up
                cv2.imshow(win, cv2.cvtColor(frame, cv2.COLOR_YUV2BGR_I420))
            key = cv2.waitKey(max(1, wait_ms)) & 0xFF
            if key in (ord("q"), 27) or cv2.getWindowProperty(win, cv2.WND_PROP_VISIBLE) < 1:
                cv2.destroyAllWindows()
                return None
            if key == ord(" "):
                sound.stop()
                while True:
                    key = cv2.waitKey(50) & 0xFF
                    if key == ord(" "):
                        return t
                    if key in (ord("q"), 27) or cv2.getWindowProperty(win, cv2.WND_PROP_VISIBLE) < 1:
                        cv2.destroyAllWindows()
                        return None
            item = ready.get()
        cv2.destroyAllWindows()
        return None
    finally:
        closing.set()
        if sound is not None:
            sound.stop()


def main() -> None:
    ensure_local_bin_on_path()
    ap = argparse.ArgumentParser(
        prog="manifestplayer",
        description="ManifestPlayer — Self-contained AV1 player that paints dropped frames back",
    )
    ap.add_argument("video", nargs="?", default=None, help="Path to video file (.mkv / .mp4)")
    ap.add_argument("--verify-only", action="store_true", help="Headless decode & reconstruction check")
    ap.add_argument("--restore", nargs="?", const="", default=None, metavar="OUTPUT",
                    help="Write the whole film again (every frame, full size) so that any player shows it smoothly")
    ap.add_argument("--register", action="store_true", help="Register ManifestPlayer as .mkv handler on Windows (HKCU)")
    args = ap.parse_args()

    if args.register:
        register_windows_file_association()
        if not args.video:
            return

    if not shutil.which("ffmpeg") and not bootstrap.ready(video=False):
        sys.exit(1)

    raw_path = args.video
    if not raw_path:
        raw_path = input("Enter video path to play in ManifestPlayer: ").strip().strip('"').strip("'")
    if not raw_path:
        print("[ERROR] No video path provided.", file=sys.stderr)
        sys.exit(1)

    vp = Path(raw_path).expanduser().resolve()
    if not vp.exists():
        print(f"[ERROR] Video not found: {vp}", file=sys.stderr)
        sys.exit(1)

    if args.restore is not None:
        out = Path(args.restore).expanduser().resolve() if args.restore else vp.with_name(f"{vp.stem}_restored{vp.suffix}")
        if out == vp:
            sys.exit("[ERROR] The restored film needs another name than the compressed one.")
        try:
            count = restore(vp, out)
        except (OSError, RuntimeError) as exc:
            sys.exit(f"\n[ERROR] Could not restore the film: {exc}")
        print(f"\r[OK] {out} | {count} frames")
        return
    if args.verify_only:
        sys.exit(verify_playback_headless(vp))
    play_interactive(vp)


if __name__ == "__main__":
    main()
