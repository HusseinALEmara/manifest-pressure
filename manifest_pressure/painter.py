"""The painter: draws the frames that were dropped between two kept ones (GPL-3.0).

It knows how many frames are missing (the count stored in the file, see gaps.py) and shares the time
between the two kept frames among them. For each missing frame it then:

1. measures where every piece of the picture moves, from the first kept frame to the second and back;
2. carries each piece along its own path to where it must be at that moment. A piece that covers
   another, or uncovers it, leaves a hole on one side: there only the frame that can see it is used;
3. slides the colours of both frames to those places and mixes them;
4. gives back the sharpness that mixing takes away, up to what the two kept frames have themselves.

No motion is stored in the file: it is measured again from the kept frames.
Frames are I420 pictures (the decoder's own layout), as one array of height * 3 / 2 rows.
"""
from __future__ import annotations

import cv2
import numpy as np

FLOW_HEIGHT = 360  # motion is measured on a small copy; more detail costs time and adds little
MIN_TRUST = 0.5  # below this the two frames do not match (a cut, a flash): do not invent a picture
MAX_SHARPEN = 2.5
_FLAT = 0.5  # detail this weak is only noise


class Motion:
    """Where everything goes between two kept frames, in both directions."""

    def __init__(self, there: np.ndarray, back: np.ndarray, trust_there: np.ndarray, trust_back: np.ndarray) -> None:
        self.there, self.back = there, back
        self.trust_there, self.trust_back = trust_there, trust_back

    @property
    def can_paint(self) -> bool:
        return float(min(self.trust_there.mean(), self.trust_back.mean())) >= MIN_TRUST


class Painter:
    """Draws in-between frames for one picture size (both sides even).

    `quick` leaves out the sharpening, for playing on a slow computer.
    """

    def __init__(self, width: int, height: int, quick: bool = False) -> None:
        if width % 2 or height % 2:
            raise ValueError("the picture's sides must be even")
        scale = min(1.0, FLOW_HEIGHT / height)
        self.size = (width, height)
        self._quick = quick
        self._small = (max(64, round(width * scale)), max(64, round(height * scale)))
        self._field = (self._small[0] // 2, self._small[1] // 2)  # one motion vector per 2x2 small pixels
        self._dis = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
        self._grid_field = _grid(*self._field)
        self._grids = (_grid(width, height), _grid(width // 2, height // 2))

    def motion(self, first: np.ndarray, second: np.ndarray) -> Motion:
        a, b = (cv2.resize(f[: self.size[1]], self._small, interpolation=cv2.INTER_AREA) for f in (first, second))
        there, back = (cv2.resize(self._dis.calc(x, y, None), self._field, interpolation=cv2.INTER_AREA) / 2 for x, y in ((a, b), (b, a)))
        return Motion(there, back, self._trust(there, back), self._trust(back, there))

    def _trust(self, flow: np.ndarray, reverse: np.ndarray) -> np.ndarray:
        # Follow the motion and then the reverse motion: an honest path returns to where it began.
        error = flow + _look_up(reverse, self._grid_field + flow)
        return np.exp(-np.sum(error * error, axis=2)).astype(np.float32)

    def paint(self, first: np.ndarray, second: np.ndarray, motion: Motion, t: float) -> np.ndarray:
        """The picture at moment `t` (0 = first frame, 1 = second frame)."""
        to_first, seen_first = self._carry(motion.there * t, motion.trust_there)
        to_second, seen_second = self._carry(motion.back * (1 - t), motion.trust_back)
        w1, w2 = (1 - t) * (seen_first + 0.02), t * (seen_second + 0.02)
        share = w1 / (w1 + w2)

        height = self.size[1]
        out = np.empty_like(first)
        out[:height] = self._luma(first[:height], second[:height], to_first, to_second, share)
        maps = self._maps(to_first, to_second, share, 1)
        # I420 keeps the two colour planes one after the other, each a quarter of the picture.
        colours = [f[height:].reshape(2, height // 2, self.size[0] // 2) for f in (first, second)]
        mixed = out[height:].reshape(2, height // 2, self.size[0] // 2)
        for plane in range(2):
            mixed[plane] = self._mix(colours[0][plane], colours[1][plane], *maps, cv2.INTER_LINEAR)[2]
        return out

    def _carry(self, step: np.ndarray, trust: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Move every vector to where its piece is now: (way back to the kept frame, how well it is seen)."""
        w, h = self._field
        # To the nearest place of the field: the vector itself keeps its exact length.
        at = cv2.add(self._grid_field, step.astype(np.float32), dtype=cv2.CV_32S)
        col, row = at[..., 0], at[..., 1]
        inside = ((col >= 0) & (col < w) & (row >= 0) & (row < h)).ravel()
        place = (row * w + col).ravel()[inside]
        weight = trust.ravel()[inside] + 0.01
        values = (weight, weight * step[..., 0].ravel()[inside], weight * step[..., 1].ravel()[inside])
        sums = (np.bincount(place, v, w * h).reshape(h, w).astype(np.float32) for v in values)
        seen, *moves = (cv2.GaussianBlur(s, (0, 0), 1.0) for s in sums)
        # Where nothing landed, go the way the neighbourhood goes.
        far_seen = cv2.blur(seen, (31, 31)) + 1e-6
        way = [-(m + 0.03 * cv2.blur(m, (31, 31)) / far_seen) / (seen + 0.03) for m in moves]
        return np.dstack(way).astype(np.float32), np.minimum(seen, 1.0)

    def _maps(self, to_first: np.ndarray, to_second: np.ndarray, share: np.ndarray, level: int) -> tuple:
        grid = self._grids[level]
        size = (grid.shape[1], grid.shape[0])
        stretch = np.array([size[0] / self._field[0], size[1] / self._field[1]], np.float32)
        ways = (cv2.resize(way * stretch, size, interpolation=cv2.INTER_LINEAR) for way in (to_first, to_second))
        return (*(cv2.convertMaps(cv2.add(grid, way), None, cv2.CV_16SC2) for way in ways),
                cv2.resize(share, size, interpolation=cv2.INTER_LINEAR))

    @staticmethod
    def _mix(a: np.ndarray, b: np.ndarray, map_a, map_b, share: np.ndarray, how: int) -> tuple:
        from_a = cv2.remap(a, *map_a, how, borderMode=cv2.BORDER_REPLICATE)
        from_b = cv2.remap(b, *map_b, how, borderMode=cv2.BORDER_REPLICATE)
        return from_a, from_b, cv2.blendLinear(from_a, from_b, share, 1.0 - share)

    def _luma(self, a: np.ndarray, b: np.ndarray, to_first: np.ndarray, to_second: np.ndarray, share: np.ndarray) -> np.ndarray:
        map_a, map_b, share = self._maps(to_first, to_second, share, 0)
        from_a, from_b, mixed = self._mix(a, b, map_a, map_b, share, cv2.INTER_LINEAR if self._quick else cv2.INTER_CUBIC)
        if self._quick:
            return mixed
        # Two pictures mixed are softer than either. Without this step the film would pulse between sharp
        # kept frames and soft painted ones.
        soft = cv2.GaussianBlur(mixed, (11, 11), 2.0)
        small = (self.size[0] // 8, self.size[1] // 8)
        part = cv2.resize(share, small, interpolation=cv2.INTER_AREA)
        want = part * _detail(from_a, small) + (1.0 - part) * _detail(from_b, small)
        extra = np.clip((want + _FLAT) / (_detail(mixed, small, soft) + _FLAT), 1.0, MAX_SHARPEN) - 1.0
        extra = cv2.resize(extra, self.size, interpolation=cv2.INTER_LINEAR)
        return cv2.blendLinear(mixed, soft, 1.0 + extra, -extra)


def _grid(w: int, h: int) -> np.ndarray:
    x, y = np.meshgrid(np.arange(w, dtype=np.float32), np.arange(h, dtype=np.float32))
    return np.dstack([x, y])


def _look_up(image: np.ndarray, where: np.ndarray) -> np.ndarray:
    return cv2.remap(image, where, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)


def _detail(plane: np.ndarray, small: tuple[int, int], soft: np.ndarray | None = None) -> np.ndarray:
    """How much fine detail each 8x8 piece of the picture carries."""
    if soft is None:
        soft = cv2.GaussianBlur(plane, (11, 11), 2.0)
    amount = cv2.resize(cv2.absdiff(plane, soft), small, interpolation=cv2.INTER_AREA)
    return cv2.blur(amount.astype(np.float32), (3, 3))


def missing_moments(t0: float, t1: float, frame_sec: float, longest: int = 8) -> list[float]:
    """Moments (0-1) of the frames dropped between two kept ones, for files that carry no counts."""
    steps = round((t1 - t0) / frame_sec)
    return [k / steps for k in range(1, steps)] if 1 < steps <= longest else []
