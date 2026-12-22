#!/usr/bin/env python3
"""mfpp — Manifest Pressure Image Compressor (GPL-3.0).

Upgrades:
- Saves inputs and outputs in the folders named in Settings (on the Desktop unless others were chosen).
- Disables Windows CMD QuickEdit Mode so accidental mouse clicks never freeze encoding.
- Supports single images AND whole folders (batch mode).
- Preserves Unicode/Arabic filenames on disk with ASCII-safe terminal labels.
"""
from __future__ import annotations

import argparse
import functools
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from manifest_pressure import bootstrap, delivery, settings, ui
from manifest_pressure.settings import inputs_root, results_root

BIN_DIR = Path.home() / ".manifest_pressure" / "bin"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
STRENGTHS = {"balanced": 34, "smaller": 39, "better": 28}  # measured: ALGORITHMS.md, section 6
_ORIG_WIN_STDIN_MODE: int | None = None


def ensure_local_bin_on_path() -> None:
    if BIN_DIR.exists():
        os.environ["PATH"] = str(BIN_DIR) + os.pathsep + os.environ.get("PATH", "")


def disable_windows_quick_edit() -> None:
    global _ORIG_WIN_STDIN_MODE
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        h_in = kernel32.GetStdHandle(-10)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(h_in, ctypes.byref(mode)):
            _ORIG_WIN_STDIN_MODE = mode.value
            kernel32.SetConsoleMode(h_in, (mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass


def restore_windows_quick_edit() -> None:
    global _ORIG_WIN_STDIN_MODE
    if os.name != "nt" or _ORIG_WIN_STDIN_MODE is None:
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleMode(ctypes.windll.kernel32.GetStdHandle(-10), _ORIG_WIN_STDIN_MODE)
    except Exception:
        pass
    _ORIG_WIN_STDIN_MODE = None


def sanitize_disk_name(name: str, fallback: str = "image") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" ._")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned[:70].strip(" ._") if cleaned else fallback


def ascii_display(name: str, fallback: str = "image") -> str:
    if all(ord(c) < 128 for c in name):
        return name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return cleaned[:45] if len(cleaned) >= 3 else fallback


def clean_input_path(raw: str) -> str:
    s = raw.strip()
    if s.startswith("& "):
        s = s[2:].strip()
    return s.strip('"').strip("'")


@functools.lru_cache(maxsize=1)
def picture_encoder() -> tuple[str, ...]:
    """libaom, or SVT-AV1 where this ffmpeg has no libaom (the container, macOS, ARM).

    At the same CRF the two are close: SVT-AV1's files were 7 to 11% smaller and a little less exact."""
    known = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, check=False).stdout
    if " libaom-av1 " in known:
        return ("-c:v", "libaom-av1", "-still-picture", "1", "-cpu-used", "6")
    return ("-c:v", "libsvtav1", "-preset", "4", "-svtav1-params", "avif=1:tune=2")


def compress_one_image(src_orig: Path, dst: Path, crf: int, no_denoise: bool) -> tuple[int, int]:
    dst.parent.mkdir(parents=True, exist_ok=True)
    vf_args = [] if no_denoise else ["-vf", "hqdn3d=1.2:1.2:2.5:2.5"]
    subprocess.run([
        "ffmpeg", "-y", "-loglevel", "error", "-i", str(src_orig), *vf_args,
        *picture_encoder(), "-crf", str(crf), "-pix_fmt", "yuv420p10le",
        str(dst),
    ], check=True, stderr=subprocess.DEVNULL if "libsvtav1" in picture_encoder() else None)  # (it prints a page about itself)
    return src_orig.stat().st_size, delivery.keep_smaller(src_orig, dst).stat().st_size


def main() -> None:
    disable_windows_quick_edit()
    try:
        ensure_local_bin_on_path()
        ap = argparse.ArgumentParser(prog="mfpp", description="mfpp — Manifest Pressure Image Compressor (AV1 10-bit AVIF)")
        ap.add_argument("input", nargs="?", default=None, help="Input image file or folder")
        ap.add_argument("output", nargs="?", default=None, help="Optional custom output path")
        ap.add_argument("--crf", type=int, default=None, help="Strength: lower = better and larger (default: the one in Settings)")
        ap.add_argument("--no-denoise", action="store_true", help="Disable pre-compression denoise")
        args = ap.parse_args()
        cfg = settings.load()
        if args.crf is None:
            args.crf = STRENGTHS.get(cfg["picture_strength"], cfg["picture_strength"])
        args.no_denoise = args.no_denoise or cfg["picture_noise"] == "off"

        if not bootstrap.ready(video=False):
            sys.exit(1)

        if not args.input:
            print("=== Manifest Pressure (mfpp) — Image Compressor (10-bit AVIF) ===")
            print("  1. Paste or drag & drop a local image OR a FOLDER of images.")
            print(f"  2. Inputs save to {inputs_root()}.")
            print(f"  3. Results save to {results_root()}.")
            print()
        raw_input = clean_input_path(args.input or input("Enter image path or folder: "))
        if not raw_input:
            print("[ERROR] No path entered.", file=sys.stderr)
            sys.exit(1)
        src_path = Path(raw_input).expanduser().resolve()
        if not src_path.exists():
            print(f"[ERROR] Path not found: {src_path}", file=sys.stderr)
            sys.exit(1)

        if src_path.is_dir():
            imgs = sorted(p for p in src_path.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS)
            if not imgs:
                print(f"[ERROR] No supported images found in folder: {src_path}", file=sys.stderr)
                sys.exit(1)
            folder_disk = sanitize_disk_name(src_path.name, fallback="images_batch")
            out_dir = results_root() / folder_disk
            out_dir.mkdir(parents=True, exist_ok=True)
            total_in = total_out = 0
            for i, img in enumerate(imgs, start=1):
                lbl = ascii_display(img.stem, fallback=f"img_{i}")
                dst = out_dir / f"{sanitize_disk_name(img.stem, fallback=f'img_{i}')}_compressed.avif"
                print(f"[{i}/{len(imgs)}] Compressing image: {lbl} ...")
                a, b = compress_one_image(img, dst, args.crf, args.no_denoise)
                total_in += a
                total_out += b
            pct = (total_out - total_in) / max(1, total_in) * 100.0
            print(f"\nBatch Done ({len(imgs)} images)! {total_in/1024:.1f} KB -> {total_out/1024:.1f} KB ({pct:+.1f}%)")
            print(f"Saved in: {out_dir}")
            return

        disk_stem = sanitize_disk_name(src_path.stem, fallback="image")
        disp_stem = ascii_display(src_path.stem, fallback="image")
        if args.output:
            dst = Path(args.output).expanduser().resolve()
            src = src_path
        else:
            in_dir = inputs_root() / disk_stem
            in_dir.mkdir(parents=True, exist_ok=True)
            src = in_dir / f"{disk_stem}_original{src_path.suffix}"
            if src.resolve() != src_path:
                shutil.copy2(src_path, src)
            out_dir = results_root() / disk_stem
            out_dir.mkdir(parents=True, exist_ok=True)
            dst = out_dir / f"{disk_stem}_compressed.avif"

        print(f"Compressing image: {disp_stem} ...")
        a, b = compress_one_image(src, dst, args.crf, args.no_denoise)
        print(f"\nDone (mfpp)! Original: {a/1024:.1f} KB -> Compressed: {b/1024:.1f} KB ({(b-a)/max(1,a)*100:+.1f}%){delivery.kept_note(a, b)}")
        print(f"Saved in: {dst.parent}")
    except KeyboardInterrupt:
        print("\n[CANCELLED] Interrupted by user.")
        sys.exit(130)
    except OSError as exc:
        ui.say("error", f"The system refused: {exc.strerror or exc}" + (f" ({exc.filename})" if exc.filename else ""))
        sys.exit(1)
    finally:
        restore_windows_quick_edit()


if __name__ == "__main__":
    main()
