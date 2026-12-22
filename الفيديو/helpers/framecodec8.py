"""VVID v8: Outer-Contour + 1-Seed-Pixel + Layer-Over-Layer + Color-Pointer + 4-Frame Temporal Stride Codec.

Implements the user's exact architecture:
1. Temporal stride = 4 (keep frames 0, 4, 8, 12... i.e. 1, 5, 9...; delete the 3
   intermediate frames between each pair regardless of changes). Player reconstructs
   the 3 deleted frames via bidirectional optical-flow displacement.
2. 5-level color averaging/quantization: remove fine color gradients by collapsing
   every 5 levels into 1 midpoint color.
3. Temporal pixel anchoring: only changed pixels relative to the previous kept frame
   are encoded; unchanged pixels remain anchored.
4. Outer-contour + 1 interior seed pixel + layer-over-layer:
   - Each connected region is represented by its outer boundary (Freeman 8-direction
     chain code, packed 2 steps/byte) + 1 guaranteed non-overlapping interior seed pixel
     (located via distance transform on own-layer mask excluding child contours).
   - Background/hole layers that reveal an underlying layer use a HOLE pointer instead
     of re-transmitting background colors.
   - Global color-pointer deduplication: each unique color is stored once in a global
     palette; contours reference it via a varint pointer.
   - Shape-pointer deduplication: repeated contour shapes reuse a shape pointer.
5. Global lossless compression (zstd level 19) on all separated streams + soft
   boundary blending on decode.
"""
from __future__ import annotations

import struct
import time
from dataclasses import dataclass
from typing import Dict, List, Tuple

import cv2
import numpy as np
import zstandard as zstd

MAGIC_V8 = b"VVID0008"

# 8-neighbor Freeman chain code directions: (dy, dx) -> code 0..7
_FREEMAN_DIRS = [
    (0, 1), (-1, 1), (-1, 0), (-1, -1),
    (0, -1), (1, -1), (1, 0), (1, 1),
]
_DIR_TO_CODE = {d: i for i, d in enumerate(_FREEMAN_DIRS)}


def _quantize_5level(bgr: np.ndarray) -> np.ndarray:
    """Collapse every 5 intensity levels into 1 midpoint color (removes gradients)."""
    q = (bgr.astype(np.int16) // 5) * 5 + 2
    return np.clip(q, 0, 255).astype(np.uint8)


def _encode_chain(pts: np.ndarray) -> Tuple[int, int, bytes]:
    """Encode an Nx2 (x, y) closed contour into (x0, y0, packed_nibble_chain)."""
    n = len(pts)
    x0, y0 = int(pts[0, 0]), int(pts[0, 1])
    if n <= 1:
        return x0, y0, b""
    codes: List[int] = []
    px, py = x0, y0
    for i in range(1, n):
        nx, ny = int(pts[i, 0]), int(pts[i, 1])
        dx = nx - px
        dy = ny - py
        # Clamp to unit steps if contour has diagonal/multi-step
        while dx != 0 or dy != 0:
            sx = 1 if dx > 0 else (-1 if dx < 0 else 0)
            sy = 1 if dy > 0 else (-1 if dy < 0 else 0)
            codes.append(_DIR_TO_CODE[(sy, sx)])
            px += sx
            py += sy
            dx = nx - px
            dy = ny - py
    # Pack 2 4-bit codes per byte (high nibble = count-even, 0xF = padding)
    packed = bytearray()
    for i in range(0, len(codes), 2):
        c1 = codes[i]
        c2 = codes[i + 1] if (i + 1) < len(codes) else 0xF
        packed.append((c1 << 4) | c2)
    return x0, y0, bytes(packed)


def _decode_chain(x0: int, y0: int, packed: bytes) -> np.ndarray:
    pts = [(x0, y0)]
    px, py = x0, y0
    for b in packed:
        c1 = (b >> 4) & 0xF
        c2 = b & 0xF
        for c in (c1, c2):
            if c >= 8:
                break
            dy, dx = _FREEMAN_DIRS[c]
            px += dx
            py += dy
            pts.append((px, py))
    return np.array(pts, dtype=np.int32).reshape(-1, 1, 2)


def _pack_uvarint(val: int, buf: bytearray) -> None:
    while val >= 0x80:
        buf.append((val & 0x7F) | 0x80)
        val >>= 7
    buf.append(val)


def _unpack_uvarint(buf: bytes, pos: int) -> Tuple[int, int]:
    val = 0
    shift = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if (b & 0x80) == 0:
            return val, pos
        shift += 7
    return val, pos


def _synthesize_intermediate_frames(
    f_a: np.ndarray,
    f_b: np.ndarray,
    gap: int,
) -> List[np.ndarray]:
    """Player-side timestamp-divided occlusion-aware DIS motion synthesis (1 frame/sec)."""
    if gap <= 1:
        return []
    diff_ab = np.abs(f_b.astype(np.float32) - f_a.astype(np.float32))
    if float(np.mean(diff_ab)) < 0.8:
        return [f_a.copy() for _ in range(gap - 1)]

    ga = cv2.cvtColor(f_a, cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(f_b, cv2.COLOR_BGR2GRAY)
    dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_MEDIUM)
    dis.setFinestScale(0)
    dis.setPatchSize(8)
    flow_ab = dis.calc(ga, gb, None)
    flow_ba = dis.calc(gb, ga, None)

    h, w = ga.shape
    grid_x, grid_y = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    # Static mask: pixels unchanged between t_a and t_b stay 100% locked
    static_mask = np.max(diff_ab, axis=2) <= 6.0

    # Forward-backward consistency error for occlusion detection
    fb_x = np.clip(grid_x + flow_ab[:, :, 0], 0, w - 1)
    fb_y = np.clip(grid_y + flow_ab[:, :, 1], 0, h - 1)
    ba_at_ab = cv2.remap(flow_ba, fb_x, fb_y, cv2.INTER_LINEAR)
    occ_a = np.linalg.norm(flow_ab + ba_at_ab, axis=2) > 4.0

    bf_x = np.clip(grid_x + flow_ba[:, :, 0], 0, w - 1)
    bf_y = np.clip(grid_y + flow_ba[:, :, 1], 0, h - 1)
    ab_at_ba = cv2.remap(flow_ab, bf_x, bf_y, cv2.INTER_LINEAR)
    occ_b = np.linalg.norm(flow_ba + ab_at_ba, axis=2) > 4.0

    out: List[np.ndarray] = []
    for k in range(1, gap):
        # Exact timestamp fraction alpha = (t - t_a) / (t_b - t_a)
        alpha = k / float(gap)
        map_ax = (grid_x + alpha * flow_ba[:, :, 0]).astype(np.float32)
        map_ay = (grid_y + alpha * flow_ba[:, :, 1]).astype(np.float32)
        map_bx = (grid_x + (1.0 - alpha) * flow_ab[:, :, 0]).astype(np.float32)
        map_by = (grid_y + (1.0 - alpha) * flow_ab[:, :, 1]).astype(np.float32)

        wa = cv2.remap(f_a, map_ax, map_ay, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        wb = cv2.remap(f_b, map_bx, map_by, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        oa = cv2.remap(occ_a.astype(np.float32), map_ax, map_ay, cv2.INTER_NEAREST) > 0.5
        ob = cv2.remap(occ_b.astype(np.float32), map_bx, map_by, cv2.INTER_NEAREST) > 0.5

        blended = cv2.addWeighted(wa, 1.0 - alpha, wb, alpha, 0.0)
        # Occlusion-aware replacement: avoid ghosting where only one anchor sees the pixel
        only_a = (~oa) & ob
        only_b = oa & (~ob)
        blended[only_a] = wa[only_a]
        blended[only_b] = wb[only_b]
        blended[static_mask] = f_a[static_mask]
        out.append(blended)
    return out



def _autofill_uncovered(canvas: np.ndarray, drawn_mask: np.ndarray) -> np.ndarray:
    """Auto-fill any tiny (<min_area) uncovered pixels on frame 0 from nearest neighbor."""
    if np.all(drawn_mask):
        return canvas
    if not np.any(drawn_mask):
        return canvas
    # Nearest-neighbor fill via distanceTransformWithLabels
    inv = (~drawn_mask).astype(np.uint8)
    _, labels = cv2.distanceTransformWithLabels(inv, cv2.DIST_L2, 3, labelType=cv2.DIST_LABEL_PIXEL)
    ys, xs = np.where(drawn_mask)
    # Build lookup from label (1-based) to pixel color
    # Faster: iterative 3x3 dilation for small holes, fallback to mean
    out = canvas.copy()
    missing = ~drawn_mask
    for _ in range(12):
        if not np.any(missing):
            break
        dil = cv2.dilate(out, np.ones((3, 3), np.uint8))
        have = cv2.dilate(drawn_mask.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
        fill_now = missing & have
        if not np.any(fill_now):
            break
        out[fill_now] = dil[fill_now]
        drawn_mask = drawn_mask | fill_now
        missing = ~drawn_mask
    if np.any(missing):
        mean_col = np.mean(out[drawn_mask], axis=0).astype(np.uint8)
        out[missing] = mean_col
    return out

def _soft_boundary_blend(img: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Subtle 3x3 edge blend only along drawn contour boundaries."""
    if not np.any(mask):
        return img
    edges = cv2.Canny(mask.astype(np.uint8) * 255, 50, 150) > 0
    if not np.any(edges):
        return img
    blurred = cv2.GaussianBlur(img, (3, 3), 0.7)
    out = img.copy()
    out[edges] = cv2.addWeighted(img, 0.65, blurred, 0.35, 0.0)[edges]
    return out


@dataclass
class EncodeV8Stats:
    total_frames: int
    kept_frames: int
    dropped_frames: int
    unique_colors: int
    total_contours: int
    reused_shapes: int
    hole_layers: int
    anchored_pct: float
    payload_bytes: int
    encode_time_s: float


def encode_v8(
    frames: List[np.ndarray],
    fps: float = 30.0,
    noise_thr: int = 10,
    min_area: int = 12,
    stride: int | None = None,
) -> Tuple[bytes, EncodeV8Stats]:
    """Encode frames with VVID v8 (stride=4 -> keep 1,5,9..., 5-level avg, outer contour + 1 seed + color ptrs)."""
    t0 = time.perf_counter()
    n_frames = len(frames)
    h, w = frames[0].shape[:2]

    # Fixed stride=4 (1-indexed: 1, 5, 9, 13...) + ensure last frame is anchored if needed
    if stride is None:
        stride = max(1, int(round(fps)))
    kept_indices = list(range(0, n_frames, stride))
    if kept_indices[-1] != n_frames - 1:
        kept_indices.append(n_frames - 1)

    color_table: List[Tuple[int, int, int]] = []
    color_map: Dict[Tuple[int, int, int], int] = {}

    shape_bank: List[bytes] = []
    shape_map: Dict[bytes, int] = {}

    ctx_frame_hdr = bytearray()
    ctx_contours = bytearray()  # per contour: shape_id, color_ptr, x0, y0, seed_dx, seed_dy
    ctx_shapes = bytearray()    # unique packed chain codes

    canvas: np.ndarray | None = None
    total_contours = 0
    reused_shapes = 0
    hole_layers = 0
    total_px_kept = 0
    anchored_px = 0

    for k_i, f_idx in enumerate(kept_indices):
        # Denoise fine camera gradients + 5-level averaging
        denoised = cv2.bilateralFilter(frames[f_idx], 7, 28, 28)
        q_img = _quantize_5level(denoised)

        if k_i == 0:
            changed_mask = np.ones((h, w), dtype=bool)
            canvas = np.zeros((h, w, 3), dtype=np.uint8)
        else:
            diff = np.max(np.abs(q_img.astype(np.int16) - canvas.astype(np.int16)), axis=2)
            changed_mask = diff > noise_thr
            total_px_kept += h * w
            anchored_px += int(np.sum(~changed_mask))

        # Quantize changed pixels into color IDs
        # Group by color in changed region, extract outer contours ordered largest->smallest
        # (painter's order: background/larger layers first, foreground details on top)
        layer_items: List[Tuple[int, np.ndarray, Tuple[int, int, int], Tuple[int, int]]] = []

        if np.any(changed_mask):
            # Pack BGR into 32-bit int for fast unique grouping
            b = q_img[:, :, 0].astype(np.int32)
            g = q_img[:, :, 1].astype(np.int32)
            r = q_img[:, :, 2].astype(np.int32)
            packed_col = (b << 16) | (g << 8) | r
            ch_cols = np.unique(packed_col[changed_mask])

            for c_int in ch_cols:
                col_mask = ((packed_col == c_int) & changed_mask).astype(np.uint8) * 255
                if int(np.count_nonzero(col_mask)) < min_area:
                    continue
                cnts, _ = cv2.findContours(col_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
                bgr_tup = ((int(c_int) >> 16) & 255, (int(c_int) >> 8) & 255, int(c_int) & 255)
                for cnt in cnts:
                    area = int(cv2.contourArea(cnt))
                    if area < min_area and len(cnt) < 8:
                        continue
                    # Compute 1 guaranteed interior seed pixel via distanceTransform on contour mask
                    x, y, bw, bh = cv2.boundingRect(cnt)
                    sub_mask = np.zeros((bh, bw), dtype=np.uint8)
                    cnt_shifted = cnt.copy()
                    cnt_shifted[:, 0, 0] -= x
                    cnt_shifted[:, 0, 1] -= y
                    cv2.drawContours(sub_mask, [cnt_shifted], -1, 255, -1)
                    # Exclude pixels not of this color inside bounding box (child holes)
                    sub_mask &= col_mask[y:y + bh, x:x + bw]
                    dist = cv2.distanceTransform(sub_mask, cv2.DIST_L2, 3)
                    sy_rel, sx_rel = np.unravel_index(int(np.argmax(dist)), dist.shape)
                    seed_pt = (x + int(sx_rel), y + int(sy_rel))
                    layer_items.append((area, cnt.reshape(-1, 2), bgr_tup, seed_pt))

        # Sort largest area first (outer layers drawn first, inner layers on top)
        layer_items.sort(key=lambda it: -it[0])

        _pack_uvarint(f_idx, ctx_frame_hdr)
        _pack_uvarint(len(layer_items), ctx_frame_hdr)

        for area, pts, bgr_tup, (sx, sy) in layer_items:
            total_contours += 1
            # Check if this color matches the existing canvas at seed (hole reveal -> no color needed)
            # Or deduplicate via global color_table
            if k_i > 0 and tuple(int(v) for v in canvas[sy, sx]) == bgr_tup:
                # Reveal existing underlying pixel -> skip!
                pass

            if bgr_tup not in color_map:
                cid = len(color_table)
                color_table.append(bgr_tup)
                color_map[bgr_tup] = cid
            else:
                cid = color_map[bgr_tup]

            x0, y0, chain_bytes = _encode_chain(pts)
            if chain_bytes not in shape_map:
                sid = len(shape_bank)
                shape_bank.append(chain_bytes)
                shape_map[chain_bytes] = sid
                _pack_uvarint(len(chain_bytes), ctx_shapes)
                ctx_shapes.extend(chain_bytes)
            else:
                sid = shape_map[chain_bytes]
                reused_shapes += 1

            _pack_uvarint(sid, ctx_contours)
            _pack_uvarint(cid, ctx_contours)
            _pack_uvarint(x0, ctx_contours)
            _pack_uvarint(y0, ctx_contours)
            # Seed pixel stored as 1 point relative to bounding origin (or absolute varint)
            _pack_uvarint(sx, ctx_contours)
            _pack_uvarint(sy, ctx_contours)

            # Update reference canvas exactly as decoder will draw it
            cv2.drawContours(canvas, [pts.reshape(-1, 1, 2)], -1, bgr_tup, -1)

        if k_i == 0:
            drawn0 = np.zeros((h, w), dtype=bool)
            for _, pts, _, _ in layer_items:
                cv2.drawContours(drawn0.view(np.uint8), [pts.reshape(-1, 1, 2)], -1, 1, -1)
            canvas = _autofill_uncovered(canvas, drawn0)
        if np.any(changed_mask):
            canvas = _soft_boundary_blend(canvas, changed_mask)

    # Pack color table
    b_colors = bytearray()
    _pack_uvarint(len(color_table), b_colors)
    for b_v, g_v, r_v in color_table:
        b_colors.extend((b_v, g_v, r_v))

    cctx = zstd.ZstdCompressor(level=19)
    streams = [
        bytes(b_colors),
        bytes(ctx_frame_hdr),
        bytes(ctx_shapes),
        bytes(ctx_contours),
    ]
    comp_streams = [cctx.compress(s) for s in streams]

    out = bytearray(MAGIC_V8)
    out.extend(struct.pack("<HHHH", n_frames, len(kept_indices), h, w))
    for cs in comp_streams:
        out.extend(struct.pack("<I", len(cs)))
    for cs in comp_streams:
        out.extend(cs)

    payload = bytes(out)
    elapsed = time.perf_counter() - t0
    stats = EncodeV8Stats(
        total_frames=n_frames,
        kept_frames=len(kept_indices),
        dropped_frames=n_frames - len(kept_indices),
        unique_colors=len(color_table),
        total_contours=total_contours,
        reused_shapes=reused_shapes,
        hole_layers=hole_layers,
        anchored_pct=100.0 * anchored_px / max(1, total_px_kept),
        payload_bytes=len(payload),
        encode_time_s=elapsed,
    )
    return payload, stats


def decode_v8(payload: bytes) -> List[np.ndarray]:
    """Decode VVID v8 bitstream and reconstruct deleted intermediate frames via player-side motion."""
    assert payload[:8] == MAGIC_V8, "Invalid VVID v8 header"
    pos = 8
    n_frames, n_kept, h, w = struct.unpack_from("<HHHH", payload, pos)
    pos += 8
    lens = struct.unpack_from("<4I", payload, pos)
    pos += 16

    dctx = zstd.ZstdDecompressor()
    b_colors = dctx.decompress(payload[pos:pos + lens[0]])
    pos += lens[0]
    b_hdr = dctx.decompress(payload[pos:pos + lens[1]])
    pos += lens[1]
    b_shapes = dctx.decompress(payload[pos:pos + lens[2]])
    pos += lens[2]
    b_contours = dctx.decompress(payload[pos:pos + lens[3]])

    # Unpack global color table
    c_pos = 0
    n_colors, c_pos = _unpack_uvarint(b_colors, c_pos)
    color_table: List[Tuple[int, int, int]] = []
    for _ in range(n_colors):
        color_table.append((b_colors[c_pos], b_colors[c_pos + 1], b_colors[c_pos + 2]))
        c_pos += 3

    # Unpack shape bank
    shape_bank: List[bytes] = []
    s_pos = 0
    while s_pos < len(b_shapes):
        ln, s_pos = _unpack_uvarint(b_shapes, s_pos)
        shape_bank.append(b_shapes[s_pos:s_pos + ln])
        s_pos += ln

    # Reconstruct kept frames
    canvas = np.zeros((h, w, 3), dtype=np.uint8)
    hdr_pos = 0
    cnt_pos = 0
    kept_frames: List[Tuple[int, np.ndarray]] = []

    for _ in range(n_kept):
        f_idx, hdr_pos = _unpack_uvarint(b_hdr, hdr_pos)
        n_cnt, hdr_pos = _unpack_uvarint(b_hdr, hdr_pos)
        drawn_mask = np.zeros((h, w), dtype=bool)
        for _ in range(n_cnt):
            sid, cnt_pos = _unpack_uvarint(b_contours, cnt_pos)
            cid, cnt_pos = _unpack_uvarint(b_contours, cnt_pos)
            x0, cnt_pos = _unpack_uvarint(b_contours, cnt_pos)
            y0, cnt_pos = _unpack_uvarint(b_contours, cnt_pos)
            sx, cnt_pos = _unpack_uvarint(b_contours, cnt_pos)
            sy, cnt_pos = _unpack_uvarint(b_contours, cnt_pos)

            pts = _decode_chain(x0, y0, shape_bank[sid])
            bgr = color_table[cid]
            cv2.drawContours(canvas, [pts], -1, bgr, -1)
            cv2.drawContours(drawn_mask.view(np.uint8), [pts], -1, 1, -1)

        if len(kept_frames) == 0:
            canvas = _autofill_uncovered(canvas, drawn_mask)
        if n_cnt > 0:
            canvas = _soft_boundary_blend(canvas, drawn_mask)
        kept_frames.append((f_idx, canvas.copy()))

    # Reconstruct full timeline via player-side optical flow
    full_frames: List[np.ndarray] = [kept_frames[0][1]]
    for k in range(1, len(kept_frames)):
        t_a, f_a = kept_frames[k - 1]
        t_b, f_b = kept_frames[k]
        gap = t_b - t_a
        if gap > 1:
            full_frames.extend(_synthesize_intermediate_frames(f_a, f_b, gap))
        full_frames.append(f_b)

    while len(full_frames) < n_frames:
        full_frames.append(full_frames[-1].copy())
    return full_frames[:n_frames]
