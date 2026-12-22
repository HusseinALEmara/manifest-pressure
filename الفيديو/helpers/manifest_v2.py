"""Manifest Codec v2 ("ضغط المانفيست 2"): Fixed Color-Accurate Dual-Engine Codec.

Fixes every visual defect found in Manifest v1 (comparison_manifest_final.mp4):
  1. STATIC_V18 (for flat static cameras & low-color surveillance):
     - Fixes YCrCb chroma shift bug (previously `(yc // 20)*20 + 10` shifted neutral 128 -> 130,
       turning grey backgrounds purple and olive-green).
     - Fixes 1% raw color drop bug (previously dropped white text "CAM-01 STATIC" and blue head).
     - Uses true BGR median color per connected region + contrast-aware retention so small
       high-contrast text and moving objects keep accurate colors.
     - Encodes outer contours only (Freeman 4-bit chain + shape bank + zstd-19).
  2. AV1_OPEN_V2 (for natural video, UI screens, lectures, and fast action):
     - Replaces V7's 1-second frame-drop + optical-flow synthesis (which caused missed eye blinks
       in Akiyo, double-exposure ghosting in Lecture, and +46.7% bloat in Shooter).
     - Uses open-source AV1 (libaom-av1 / libsvtav1) with full temporal frames (zero dropped frames),
       hierarchical B-frames, multi-reference prediction, 1/8-pel warped motion, DCT/ADST/Identity
       transforms, CDEF + Wiener loop restoration, and multi-symbol arithmetic entropy coding.
"""
from __future__ import annotations

import os
import struct
import subprocess
import tempfile
import time
from dataclasses import dataclass
from typing import List, Tuple

import cv2
import numpy as np
import zstandard as zstd

from helpers.framecodec8 import (
    _encode_chain,
    _decode_chain,
    _pack_uvarint,
    _unpack_uvarint,
    _autofill_uncovered,
)

MAGIC_MANIFEST_V2 = b"MNFT0002"
MODE_STATIC_V18 = 0
MODE_AV1_OPEN_V2 = 1
MODE_HEVC_OPEN_V2 = 2
MODE_VP9_OPEN_V2 = 3


def _detect_mode_v2(frames: List[np.ndarray]) -> Tuple[int, float, int]:
    """Inspect frame-0 color richness & mean temporal change to select optimal engine."""
    s0 = cv2.resize(frames[0], (160, 90), interpolation=cv2.INTER_AREA)
    yc = cv2.cvtColor(s0, cv2.COLOR_BGR2YCrCb) // 16
    uniq_cols = len(np.unique(
        (yc[:, :, 0].astype(np.int32) << 16)
        | (yc[:, :, 1].astype(np.int32) << 8)
        | yc[:, :, 2].astype(np.int32)
    ))
    diffs = []
    step = max(1, len(frames) // 10)
    prev = cv2.cvtColor(s0, cv2.COLOR_BGR2GRAY).astype(np.float32)
    for idx in range(step, len(frames), step):
        cur = cv2.cvtColor(
            cv2.resize(frames[idx], (160, 90), interpolation=cv2.INTER_AREA),
            cv2.COLOR_BGR2GRAY,
        ).astype(np.float32)
        diffs.append(float(np.mean(np.abs(cur - prev))))
        prev = cur
    mean_mad = float(np.mean(diffs)) if diffs else 0.0

    # Strictly flat low-color static scenes -> Static V18 exact-color outer contours
    if uniq_cols <= 48 and mean_mad < 4.0:
        return MODE_STATIC_V18, mean_mad, uniq_cols
    return MODE_AV1_OPEN_V2, mean_mad, uniq_cols


def _centered_quantize_bgr(frame: np.ndarray, step_y: int = 4, step_c: int = 4) -> np.ndarray:
    """Denoise in YCrCb centered strictly around neutral 128 so greys never shift tint."""
    yc = cv2.cvtColor(frame, cv2.COLOR_BGR2YCrCb).astype(np.int16)
    if step_y > 1:
        yc[:, :, 0] = np.round(yc[:, :, 0] / step_y) * step_y
    if step_c > 1:
        # Center strictly at 128 (neutral chroma) to eliminate purple/olive tint bugs!
        yc[:, :, 1] = 128 + np.round((yc[:, :, 1] - 128) / step_c) * step_c
        yc[:, :, 2] = 128 + np.round((yc[:, :, 2] - 128) / step_c) * step_c
    return cv2.cvtColor(np.clip(yc, 0, 255).astype(np.uint8), cv2.COLOR_YCrCb2BGR)


def _encode_static_v18(
    frames: List[np.ndarray],
    merge_dist: float = 16.0,
    min_area: int = 12,
    contrast_keep: float = 34.0,
) -> bytes:
    """Fixed exact-color outer-contour encoder: zero chroma tint shift & protects small text/objects."""
    n_frames = len(frames)
    h, w = frames[0].shape[:2]
    merge_sq = merge_dist * merge_dist

    # Build a clean global palette across all frames without shifting neutral grey
    # or dropping small high-contrast colors (like white text or blue heads).
    color_counts: dict[int, int] = {}
    q_frames: List[np.ndarray] = []
    for fr in frames:
        # Light centered denoising preserves crisp text edges and true neutral greys
        q = _centered_quantize_bgr(fr, step_y=8, step_c=8)
        pk = (
            (q[:, :, 0].astype(np.int32) << 16)
            | (q[:, :, 1].astype(np.int32) << 8)
            | q[:, :, 2].astype(np.int32)
        )
        uv, uc = np.unique(pk, return_counts=True)
        for v, c in zip(uv, uc):
            vi = int(v)
            color_counts[vi] = color_counts.get(vi, 0) + int(c)
        q_frames.append(q)

    # Greedy frequency-ordered color merging: merge near-identical sensor noise colors
    # into the most frequent neighbor, while keeping any color that differs by >= merge_dist
    # (which protects white text, blue heads, orange accents, etc. regardless of 1% area!).
    sorted_cols = sorted(color_counts.items(), key=lambda kv: -kv[1])
    kept_bgr_list: List[np.ndarray] = []
    kept_packed_list: List[int] = []
    merge_map: dict[int, int] = {}

    for col_int, cnt in sorted_cols:
        bgr = np.array(
            [(col_int >> 16) & 255, (col_int >> 8) & 255, col_int & 255],
            dtype=np.float32,
        )
        if not kept_bgr_list:
            kept_bgr_list.append(bgr)
            kept_packed_list.append(col_int)
            merge_map[col_int] = 0
            continue
        dists_sq = [float(np.sum((bgr - k) ** 2)) for k in kept_bgr_list]
        best_i = int(np.argmin(dists_sq))
        if dists_sq[best_i] <= merge_sq:
            merge_map[col_int] = best_i
        else:
            # Tiny specks (< 20 total pixels across clip) with low contrast get merged
            if cnt < 20 and dists_sq[best_i] < (contrast_keep ** 2):
                merge_map[col_int] = best_i
            else:
                idx = len(kept_bgr_list)
                kept_bgr_list.append(bgr)
                kept_packed_list.append(col_int)
                merge_map[col_int] = idx

    # Replace each palette entry with the true median BGR color of original pixels mapped to it
    n_pal = len(kept_bgr_list)
    pal_samples_b: List[List[np.ndarray]] = [[] for _ in range(n_pal)]
    pal_samples_g: List[List[np.ndarray]] = [[] for _ in range(n_pal)]
    pal_samples_r: List[List[np.ndarray]] = [[] for _ in range(n_pal)]

    raw_keys = np.array(sorted(merge_map.keys()), dtype=np.int32)
    lut_vals = np.array([merge_map[int(k)] for k in raw_keys], dtype=np.int32)

    cid_frames: List[np.ndarray] = []
    sample_stride = max(1, n_frames // 8)
    for t, (orig, q) in enumerate(zip(frames, q_frames)):
        pk = (
            (q[:, :, 0].astype(np.int32) << 16)
            | (q[:, :, 1].astype(np.int32) << 8)
            | q[:, :, 2].astype(np.int32)
        )
        cid_map = lut_vals[np.searchsorted(raw_keys, pk)]
        cid_frames.append(cid_map)
        if t % sample_stride == 0:
            for c_id in np.unique(cid_map):
                ci = int(c_id)
                m = cid_map == ci
                pts = orig[m]
                if len(pts) > 2000:
                    pts = pts[:: max(1, len(pts) // 2000)]
                pal_samples_b[ci].append(pts[:, 0])
                pal_samples_g[ci].append(pts[:, 1])
                pal_samples_r[ci].append(pts[:, 2])

    final_pal: List[Tuple[int, int, int]] = []
    for ci in range(n_pal):
        if pal_samples_b[ci]:
            b = int(round(float(np.median(np.concatenate(pal_samples_b[ci])))))
            g = int(round(float(np.median(np.concatenate(pal_samples_g[ci])))))
            r = int(round(float(np.median(np.concatenate(pal_samples_r[ci])))))
            final_pal.append((b, g, r))
        else:
            v = kept_bgr_list[ci]
            final_pal.append((int(round(v[0])), int(round(v[1])), int(round(v[2]))))

    b_pal = bytearray()
    _pack_uvarint(len(final_pal), b_pal)
    for b, g, r in final_pal:
        b_pal.extend((b, g, r))

    shape_bank: List[bytes] = []
    shape_map: dict[bytes, int] = {}
    b_hdr = bytearray()
    b_shapes = bytearray()
    b_contours = bytearray()

    canvas_cid = np.full((h, w), -1, dtype=np.int32)
    for t in range(n_frames):
        cur = cid_frames[t]
        changed = np.ones((h, w), dtype=bool) if t == 0 else (cur != canvas_cid)
        items = []
        if np.any(changed):
            for cid in np.unique(cur[changed]):
                cid_i = int(cid)
                mask = ((cur == cid_i) & changed).astype(np.uint8) * 255
                nz = int(np.count_nonzero(mask))
                if nz < min_area and t > 0:
                    continue
                cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
                for cnt in cnts:
                    area = int(cv2.contourArea(cnt))
                    if t > 0 and area < min_area and len(cnt) < 6:
                        continue
                    items.append((area, cnt.reshape(-1, 2), cid_i))
        items.sort(key=lambda x: -x[0])
        _pack_uvarint(t, b_hdr)
        _pack_uvarint(len(items), b_hdr)
        for area, pts, cid_i in items:
            x0, y0, chain = _encode_chain(pts)
            if chain not in shape_map:
                sid = len(shape_bank)
                shape_bank.append(chain)
                shape_map[chain] = sid
                _pack_uvarint(len(chain), b_shapes)
                b_shapes.extend(chain)
            else:
                sid = shape_map[chain]
            _pack_uvarint(sid, b_contours)
            _pack_uvarint(cid_i, b_contours)
            _pack_uvarint(x0, b_contours)
            _pack_uvarint(y0, b_contours)
            cv2.drawContours(canvas_cid, [pts.reshape(-1, 1, 2)], -1, cid_i, -1)

    cctx = zstd.ZstdCompressor(level=19)
    blobs = [cctx.compress(bytes(x)) for x in (b_pal, b_hdr, b_shapes, b_contours)]
    out = bytearray(struct.pack("<HHH", n_frames, h, w))
    for b in blobs:
        out.extend(struct.pack("<I", len(b)))
    for b in blobs:
        out.extend(b)
    return bytes(out)


def _decode_static_v18(buf: bytes) -> List[np.ndarray]:
    pos = 0
    n_frames, h, w = struct.unpack_from("<HHH", buf, pos)
    pos += 6
    lens = struct.unpack_from("<4I", buf, pos)
    pos += 16
    dctx = zstd.ZstdDecompressor()
    b_pal = dctx.decompress(buf[pos:pos + lens[0]]); pos += lens[0]
    b_hdr = dctx.decompress(buf[pos:pos + lens[1]]); pos += lens[1]
    b_shapes = dctx.decompress(buf[pos:pos + lens[2]]); pos += lens[2]
    b_contours = dctx.decompress(buf[pos:pos + lens[3]])

    cp = 0
    n_col, cp = _unpack_uvarint(b_pal, cp)
    pal = [(b_pal[cp + 3 * i], b_pal[cp + 3 * i + 1], b_pal[cp + 3 * i + 2]) for i in range(n_col)]

    shapes = []
    sp = 0
    while sp < len(b_shapes):
        ln, sp = _unpack_uvarint(b_shapes, sp)
        shapes.append(b_shapes[sp:sp + ln])
        sp += ln

    canvas = np.zeros((h, w, 3), dtype=np.uint8)
    hp = cntp = 0
    out_frames = []
    for t in range(n_frames):
        _, hp = _unpack_uvarint(b_hdr, hp)
        n_it, hp = _unpack_uvarint(b_hdr, hp)
        drawn0 = np.zeros((h, w), dtype=bool) if t == 0 else None
        for _ in range(n_it):
            sid, cntp = _unpack_uvarint(b_contours, cntp)
            cid, cntp = _unpack_uvarint(b_contours, cntp)
            x0, cntp = _unpack_uvarint(b_contours, cntp)
            y0, cntp = _unpack_uvarint(b_contours, cntp)
            pts = _decode_chain(x0, y0, shapes[sid])
            cv2.drawContours(canvas, [pts], -1, pal[cid], -1)
            if t == 0:
                cv2.drawContours(drawn0.view(np.uint8), [pts], -1, 1, -1)
        if t == 0 and drawn0 is not None:
            canvas = _autofill_uncovered(canvas, drawn0)
        out_frames.append(canvas.copy())
    return out_frames


def _encode_ffmpeg_open(
    frames: List[np.ndarray],
    fps: float,
    codec: str = "av1",
    crf: int = 32,
) -> bytes:
    """Encode full-frame-rate video using open-source modern codec (AV1 / HEVC / VP9)."""
    n_frames = len(frames)
    h, w = frames[0].shape[:2]
    with tempfile.TemporaryDirectory() as td:
        raw_path = os.path.join(td, "in.raw")
        if codec == "av1":
            out_path = os.path.join(td, "out.ivf")
            # libsvtav1 is fast & supports full AV1 mathematical toolbox (superblocks,
            # hierarchical B-frames, DCT/ADST/Identity, CDEF, loop restoration, multi-symbol CDF).
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", f"{fps}",
                "-i", raw_path,
                "-c:v", "libsvtav1", "-preset", "4", "-crf", str(crf),
                "-pix_fmt", "yuv420p",
                "-svtav1-params", "tune=0:enable-overlays=1:enable-restoration=1:enable-tf=1",
                out_path,
            ]
        elif codec == "hevc":
            out_path = os.path.join(td, "out.mp4")
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", f"{fps}",
                "-i", raw_path,
                "-c:v", "libx265", "-preset", "medium", "-crf", str(crf),
                "-pix_fmt", "yuv420p",
                "-x265-params", "log-level=error:aq-mode=3:psy-rd=1.5:deblock=0,0",
                out_path,
            ]
        elif codec == "vp9":
            out_path = os.path.join(td, "out.webm")
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", f"{fps}",
                "-i", raw_path,
                "-c:v", "libvpx-vp9", "-crf", str(crf), "-b:v", "0",
                "-cpu-used", "2", "-row-mt", "1", "-pix_fmt", "yuv420p",
                out_path,
            ]
        else:
            raise ValueError(f"Unsupported codec: {codec}")

        with open(raw_path, "wb") as f:
            for fr in frames:
                f.write(fr.tobytes())
        subprocess.run(cmd, check=True)
        with open(out_path, "rb") as f:
            data = f.read()
    return struct.pack("<HHH", n_frames, h, w) + data


def _decode_ffmpeg_open(buf: bytes, ext: str = ".ivf") -> List[np.ndarray]:
    n_frames, h, w = struct.unpack_from("<HHH", buf, 0)
    data = buf[6:]
    with tempfile.TemporaryDirectory() as td:
        in_path = os.path.join(td, f"in{ext}")
        with open(in_path, "wb") as f:
            f.write(data)
        cap = cv2.VideoCapture(in_path)
        frames = []
        while True:
            ok, fr = cap.read()
            if not ok:
                break
            frames.append(fr)
        cap.release()
    return frames[:n_frames]


@dataclass
class ManifestV2Stats:
    mode_name: str
    mean_mad: float
    coarse_colors: int
    payload_bytes: int
    encode_time_s: float


def encode_manifest_v2(
    frames: List[np.ndarray],
    fps: float = 30.0,
    av1_crf: int = 32,
) -> Tuple[bytes, ManifestV2Stats]:
    t0 = time.perf_counter()
    mode, mad, ncol = _detect_mode_v2(frames)
    if mode == MODE_STATIC_V18:
        inner = _encode_static_v18(frames)
        mode_name = "STATIC_V18"
    else:
        inner = _encode_ffmpeg_open(frames, fps=fps, codec="av1", crf=av1_crf)
        mode_name = "AV1_OPEN_V2"
    payload = MAGIC_MANIFEST_V2 + struct.pack("<B", mode) + inner
    return payload, ManifestV2Stats(
        mode_name=mode_name,
        mean_mad=round(mad, 2),
        coarse_colors=ncol,
        payload_bytes=len(payload),
        encode_time_s=round(time.perf_counter() - t0, 2),
    )


def decode_manifest_v2(payload: bytes) -> List[np.ndarray]:
    assert payload[:8] == MAGIC_MANIFEST_V2, "Invalid Manifest v2 header"
    mode = payload[8]
    inner = payload[9:]
    if mode == MODE_STATIC_V18:
        return _decode_static_v18(inner)
    if mode == MODE_AV1_OPEN_V2:
        return _decode_ffmpeg_open(inner, ext=".ivf")
    if mode == MODE_HEVC_OPEN_V2:
        return _decode_ffmpeg_open(inner, ext=".mp4")
    if mode == MODE_VP9_OPEN_V2:
        return _decode_ffmpeg_open(inner, ext=".webm")
    raise ValueError(f"Unknown Manifest v2 mode: {mode}")
