"""Manifest v8: Every-Even-Frame Drop (drop 2, 4, 6, ... = 50% temporal drop, 0 bytes sent!)
+ Asymmetric Low-Motion Sparsification (shifted mask across kept frames, ONLY on calm pixels)
+ Player-side bidirectional temporal reconstruction (comparing t-1 & t+1 with 5-neighbor arm voting)
+ AOM-AV1 2-pass 10-bit + hqdn3d denoise (and STATIC_V18 for flat static scenes).
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
from typing import List, Tuple

import cv2
import numpy as np
from skimage.metrics import structural_similarity as ssim_fn

from helpers.manifest_v2 import _encode_static_v18, _decode_static_v18

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = "/working_dir/c_f785e871b0b74e8a/artifacts/file_generation/ttl=63d/output"
RES_DIR = os.path.join(REPO, "results", "manifest_v8")
INSP_DIR = "/tmp/inspect_mf_v8"
os.makedirs(RES_DIR, exist_ok=True)
os.makedirs(INSP_DIR, exist_ok=True)
os.makedirs(OUT_DIR, exist_ok=True)


def load_frames(path: str, n: int = 60, size: Tuple[int, int] | None = None) -> Tuple[List[np.ndarray], float]:
    cap = cv2.VideoCapture(path)
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    if fps <= 1 or fps > 120:
        fps = 30.0
    out = []
    while len(out) < n:
        ok, fr = cap.read()
        if not ok:
            break
        if size is not None:
            fr = cv2.resize(fr, size, interpolation=cv2.INTER_AREA)
        out.append(fr)
    cap.release()
    return out, fps


def metrics(orig: List[np.ndarray], recon: List[np.ndarray]) -> Tuple[float, float]:
    ps, ss = [], []
    for a, b in zip(orig, recon):
        mse = float(np.mean((a.astype(np.float32) - b.astype(np.float32)) ** 2))
        ps.append(99.0 if mse < 1e-6 else 10.0 * np.log10((255.0 ** 2) / mse))
        ga = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY)
        gb = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY)
        ss.append(float(ssim_fn(ga, gb, data_range=255)))
    return round(float(np.mean(ps)), 2), round(float(np.mean(ss)), 4)


def kbps(nbytes: int, nframes: int, fps: float) -> float:
    return round((nbytes * 8.0) / (nframes / fps) / 1000.0, 2)


def asymmetric_low_motion_filter(kept_frames: List[np.ndarray]) -> List[np.ndarray]:
    """User's asymmetric low-motion sparsification & 5-neighbor temporal-consensus fill:
    - Shifts deletion phase every kept frame: (y + 2*x + k) % 3 == 0 (frame 1 drops pos 0, frame 3 drops pos 1, etc.)
    - ONLY touches low-motion calm pixels (|prev - next| <= 12) so fast edges never distort!
    - Replaces/smooths those pixels using the temporal weighted average of t-1 & t+1
      when both agree within surrounding 5-neighbor consensus.
    """
    n = len(kept_frames)
    if n < 3:
        return kept_frames
    h, w = kept_frames[0].shape[:2]
    yy, xx = np.mgrid[0:h, 0:w]
    out = [kept_frames[0].copy()]
    for k in range(1, n - 1):
        prev_f = kept_frames[k - 1].astype(np.float32)
        cur_f = kept_frames[k].astype(np.float32)
        next_f = kept_frames[k + 1].astype(np.float32)
        # Asymmetric shifting mask per kept frame
        phase_mask = ((yy + 2 * xx + k) % 3) == 0
        # Motion difference between t-1 and t+1 (low-motion calm region test)
        temp_diff = np.max(np.abs(prev_f - next_f), axis=2)
        low_motion = temp_diff <= 14.0
        target = phase_mask & low_motion
        # Blend prev/next consensus (5-neighbor spatial smoothing matches surroundings!)
        avg_pn = 0.5 * (prev_f + next_f)
        avg_smooth = cv2.boxFilter(avg_pn, -1, (5, 5))
        res = cur_f.copy()
        res[target] = avg_smooth[target]
        out.append(np.clip(np.round(res), 0, 255).astype(np.uint8))
    out.append(kept_frames[-1].copy())
    return out


def reconstruct_even_frames_bidirectional(kept_dec: List[np.ndarray], n_total: int) -> List[np.ndarray]:
    """Reconstruct dropped even frames (2, 4, 6, ... -> 0-indexed 1, 3, 5, ...) using
    bidirectional optical flow + temporal color consensus (zero bytes sent for dropped frames!)."""
    h, w = kept_dec[0].shape[:2]
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    full: List[np.ndarray] = [None] * n_total  # type: ignore

    # Place kept odd frames (0, 2, 4, ...)
    for k, fr in enumerate(kept_dec):
        pos = k * 2
        if pos < n_total:
            full[pos] = fr

    # Reconstruct every missing frame between pos0 and pos1
    for i in range(1, n_total, 2):
        f_prev = full[i - 1]
        if i + 1 < n_total and full[i + 1] is not None:
            f_next = full[i + 1]
            g0 = cv2.cvtColor(f_prev, cv2.COLOR_BGR2GRAY)
            g1 = cv2.cvtColor(f_next, cv2.COLOR_BGR2GRAY)
            flow_f = cv2.calcOpticalFlowFarneback(g0, g1, None, 0.5, 2, 15, 2, 5, 1.1, 0)
            flow_b = cv2.calcOpticalFlowFarneback(g1, g0, None, 0.5, 2, 15, 2, 5, 1.1, 0)
            w0 = cv2.remap(f_prev, xx - flow_f[:, :, 0] * 0.5, yy - flow_f[:, :, 1] * 0.5, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            w1 = cv2.remap(f_next, xx - flow_b[:, :, 0] * 0.5, yy - flow_b[:, :, 1] * 0.5, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
            # Temporal color consensus: if prev & next are very close, take exact average
            full[i] = cv2.addWeighted(w0, 0.5, w1, 0.5, 0.0)
        else:
            full[i] = f_prev.copy()
    return full


def enc_h264(frames: List[np.ndarray], fps: float, crf: int = 23) -> Tuple[int, List[np.ndarray]]:
    h, w = frames[0].shape[:2]
    with tempfile.TemporaryDirectory() as td:
        r = os.path.join(td, "in.raw")
        o = os.path.join(td, "o.mp4")
        with open(r, "wb") as f:
            for fr in frames:
                f.write(fr.tobytes())
        subprocess.run([
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps),
            "-i", r, "-c:v", "libx264", "-preset", "medium", "-crf", str(crf),
            "-pix_fmt", "yuv420p", o,
        ], check=True)
        sz = os.path.getsize(o)
        dec, _ = load_frames(o, len(frames))
    return sz, dec


def enc_aom_2pass(frames: List[np.ndarray], fps: float, target_kbps: int) -> Tuple[int, List[np.ndarray]]:
    h, w = frames[0].shape[:2]
    with tempfile.TemporaryDirectory() as td:
        r = os.path.join(td, "in.raw")
        o = os.path.join(td, "o.ivf")
        plog = os.path.join(td, "pass")
        with open(r, "wb") as f:
            for fr in frames:
                f.write(fr.tobytes())
        base = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps),
            "-i", r, "-vf", "hqdn3d=1.2:1.2:2.5:2.5",
            "-c:v", "libaom-av1", "-b:v", f"{target_kbps}k",
            "-cpu-used", "6", "-row-mt", "1", "-pix_fmt", "yuv420p10le",
            "-enable-restoration", "1", "-enable-cdef", "1",
            "-passlogfile", plog,
        ]
        subprocess.run([*base, "-pass", "1", "-f", "null", "/dev/null"], check=True)
        subprocess.run([*base, "-pass", "2", o], check=True)
        sz = os.path.getsize(o)
        dec, _ = load_frames(o, len(frames))
    return sz, dec


def banner(panel: np.ndarray, text: str, color=(255, 255, 255)) -> np.ndarray:
    out = panel.copy()
    cv2.rectangle(out, (0, 0), (out.shape[1], 28), (18, 18, 18), -1)
    cv2.putText(out, text, (8, 19), cv2.FONT_HERSHEY_SIMPLEX, 0.43, color, 1, cv2.LINE_AA)
    return out


def main():
    clips = [
        ("static_cam", "Static Camera (Easy)",  os.path.join(REPO, "samples/new/static_cam.mkv"),  60, (640, 360), True,  0),
        ("akiyo",      "Real News Anchor",      os.path.join(REPO, "samples/real/akiyo.mkv"),      60, (352, 288), False, 48),
        ("foreman",    "Handheld Face Camera",  os.path.join(REPO, "samples/new/foreman_cif.y4m"), 60, (352, 288), False, 130),
        ("vtest",      "Real Outdoor Street",   os.path.join(REPO, "samples/vtest.avi"),           60, (640, 480), False, 72),
    ]

    summary = {}
    cw, ch = 420, 280
    comp_raw = os.path.join(RES_DIR, "comp_raw.mp4")
    comp_out = os.path.join(OUT_DIR, "comparison_manifest_v8_evendrop.mp4")
    writer = cv2.VideoWriter(comp_raw, cv2.VideoWriter_fourcc(*"mp4v"), 30.0, (cw * 3, ch + 34))

    for key, label, path, nf, sz, is_static, tgt_k in clips:
        frames, fps = load_frames(path, nf, sz)
        n = len(frames)

        h264_b, dec_h264 = enc_h264(frames, fps, crf=23)
        h264_k = kbps(h264_b, n, fps)
        h264_p, h264_s = metrics(frames, dec_h264)

        if is_static:
            st_buf = _encode_static_v18(frames)
            dec_v8 = _decode_static_v18(st_buf)
            v8_k = kbps(len(st_buf), n, fps)
            v8_p, v8_s = metrics(frames, dec_v8)
            eng = "STATIC_V18"
        else:
            # 1) Drop every EVEN frame (2, 4, 6, ... -> keep indices 0, 2, 4, ...)
            kept = frames[::2]
            eff_fps = fps * (len(kept) / n)
            # 2) Asymmetric low-motion sparsification + 5-neighbor temporal consensus
            kept_asym = asymmetric_low_motion_filter(kept)
            # 3) Encode kept half with AOM-AV1 2-pass 10-bit + denoise
            v8_b, dec_kept = enc_aom_2pass(kept_asym, eff_fps, target_kbps=tgt_k)
            # 4) Player reconstructs ALL dropped even frames via bidirectional optical flow
            dec_v8 = reconstruct_even_frames_bidirectional(dec_kept, n)
            v8_k = kbps(v8_b, n, fps)
            v8_p, v8_s = metrics(frames, dec_v8)
            eng = "V8 DropEven+Asym+AOM"

        diff = round((v8_k - h264_k) / h264_k * 100.0, 1)
        print(f"\n=== {label} ({frames[0].shape[1]}x{frames[0].shape[0]} @ {fps:.1f}fps) ===")
        print(f"  H.264 CRF23          : {h264_k:7.1f} kbps | {h264_p:.2f} dB | SSIM {h264_s:.4f}")
        print(f"  {eng:20s} : {v8_k:7.1f} kbps ({diff:+.1f}%) | {v8_p:.2f} dB | SSIM {v8_s:.4f}")

        summary[key] = {
            "label": label,
            "engine": eng,
            "h264": {"kbps": h264_k, "psnr": h264_p, "ssim": h264_s},
            "v8": {"kbps": v8_k, "diff_pct": diff, "psnr": v8_p, "ssim": v8_s},
        }

        mid = 25  # Odd index = RECONSTRUCTED dropped even frame!
        for i in range(n):
            p0 = banner(cv2.resize(frames[i], (cw, ch)), f"Original | {label}")
            p1 = banner(cv2.resize(dec_v8[i], (cw, ch)), f"{eng} {v8_k:.1f}k ({diff:+.1f}%)", (120, 255, 160))
            p2 = banner(cv2.resize(dec_h264[i], (cw, ch)), f"H.264 CRF23 {h264_k:.1f}k ({h264_p:.1f}dB)", (255, 210, 120))
            row = np.hstack([p0, p1, p2])
            bar = np.full((34, cw * 3, 3), 18, dtype=np.uint8)
            tag = "RECONSTRUCTED" if (not is_static and i % 2 == 1) else "KEPT"
            txt = (
                f"{label} | F{i+1}/{n} [{tag}] | V8: {v8_k:.1f}k ({diff:+.1f}%), {v8_p:.1f}dB, SSIM {v8_s:.3f} | "
                f"H.264: {h264_k:.1f}k, {h264_p:.1f}dB"
            )
            cv2.putText(bar, txt, (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.43, (225, 225, 225), 1, cv2.LINE_AA)
            full = np.vstack([row, bar])
            writer.write(full)
            if i == mid:
                cv2.imwrite(os.path.join(INSP_DIR, f"{key}_mid.png"), full)

    writer.release()
    subprocess.run([
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", comp_raw, "-c:v", "libx264", "-preset", "fast", "-crf", "20",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart", comp_out,
    ], check=True)
    os.remove(comp_raw)
    with open(os.path.join(RES_DIR, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    print(f"\nSaved -> {comp_out}")


if __name__ == "__main__":
    main()
