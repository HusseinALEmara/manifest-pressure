"""Tests for the painter and the player's picture stream."""
from __future__ import annotations

import shutil
import subprocess
import time
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

from manifest_pressure import player
from manifest_pressure.painter import Painter, missing_moments

W, H = 640, 360


def scene(shift: float) -> np.ndarray:
    """A textured wall, with a textured square that has moved `shift` pixels to the right."""
    rng = np.random.default_rng(1)
    wall = cv2.GaussianBlur(rng.integers(0, 255, (H, W, 3), np.uint8), (0, 0), 3)
    square = cv2.GaussianBlur(rng.integers(0, 255, (120, 120, 3), np.uint8), (0, 0), 2)
    square = cv2.normalize(square, None, 120, 255, cv2.NORM_MINMAX)
    place = np.float32([[1, 0, 200 + shift], [0, 1, 120]])
    mask = cv2.warpAffine(np.ones((120, 120), np.float32), place, (W, H))[..., None]
    return cv2.cvtColor((wall * (1 - mask) + cv2.warpAffine(square, place, (W, H)) * mask).astype(np.uint8), cv2.COLOR_BGR2YUV_I420)


def error(a, b) -> float:
    return float(np.mean((a.astype(np.float32) - b) ** 2))


def test_a_moving_object_is_painted_where_it_really_was() -> None:
    first, second = scene(0), scene(24)
    p = Painter(W, H)
    motion = p.motion(first, second)
    for t in (0.25, 0.5, 0.75):
        painted, truth = p.paint(first, second, motion, t), scene(24 * t)
        # Far closer than freezing the earlier frame, which is what any other player does.
        assert error(painted, truth) < 0.15 * error(first, truth)


def test_painted_frames_are_as_sharp_as_kept_ones() -> None:
    # Mixing two pictures softens them; the film would pulse between sharp and soft.
    rng = np.random.default_rng(4)
    still = np.vstack([cv2.GaussianBlur(rng.integers(0, 255, (H, W), np.uint8), (0, 0), 1.2), np.full((H // 2, W), 128, np.uint8)])
    noisy = [np.clip(still + rng.normal(0, 6, still.shape), 0, 255).astype(np.uint8) for _ in range(2)]
    detail = lambda f: float(cv2.absdiff(f[:H], cv2.GaussianBlur(f[:H], (0, 0), 2)).mean())  # noqa: E731
    p = Painter(W, H)
    painted = p.paint(*noisy, p.motion(*noisy), 0.5)
    assert detail(painted) == pytest.approx(detail(noisy[0]), rel=0.08)


def test_odd_sizes_are_refused() -> None:
    with pytest.raises(ValueError):
        Painter(641, 360)


def test_unrelated_pictures_are_not_mixed() -> None:
    rng = np.random.default_rng(2)
    a, b = (cv2.GaussianBlur(rng.integers(0, 255, (H * 3 // 2, W), np.uint8), (0, 0), 4) for _ in range(2))
    assert not Painter(W, H).motion(a, b).can_paint


def test_missing_moments() -> None:
    assert missing_moments(1.0, 1.0 + 1 / 30, 1 / 30) == []
    assert missing_moments(1.0, 1.0 + 3 / 30, 1 / 30) == pytest.approx([1 / 3, 2 / 3])
    assert missing_moments(1.0, 3.0, 1 / 30) == []  # a still picture, not a dropped frame


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
def test_dropped_frames_come_back_in_order(tmp_path: Path) -> None:
    clip = tmp_path / "half.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:r=30:d=2", "-vf", "select='not(mod(n,2))'",
                    "-fps_mode", "vfr", "-c:v", "libx264", "-preset", "ultrafast", str(clip)], check=True)
    kept = list(player.decoded_frames(clip, 320, 180))
    assert len(kept) == 30
    out = list(player.with_painted_frames(iter(kept), 320, 180, 30.0))
    assert [round(t * 30) for t, _, _ in out] == list(range(59))
    assert sum(painted for _, _, painted in out) == 29
    # A player that is always late paints nothing and still shows every real frame.
    assert len(list(player.with_painted_frames(iter(kept), 320, 180, 30.0, hurry=lambda _t: True))) == 30


@pytest.mark.skipif(not shutil.which("ffplay"), reason="ffplay is not installed")
def test_the_sound_goes_on_from_the_exact_place(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ffplay's own seek fell back to the previous reference frame, so a pause replayed seconds of sound.
    monkeypatch.setenv("SDL_AUDIODRIVER", "dummy")
    clip = tmp_path / "long_gop.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:r=30:d=12", "-f", "lavfi", "-i", "sine=d=12",
                    "-c:v", "libx264", "-preset", "ultrafast", "-g", "900", "-c:a", "aac", str(clip)], check=True)
    sound = player.Sound(clip, 8.0)
    try:
        assert sound.ticking.is_set()
        assert 7.9 < sound.now() < 8.6
        before, since = sound.now(), time.monotonic()
        time.sleep(1.0)
        assert sound.now() - before == pytest.approx(time.monotonic() - since, abs=0.15)
    finally:
        sound.stop()
