"""Tests for the frame planner, the list of gaps, and getting the whole film back."""
from __future__ import annotations

import json
import shutil
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
cv2 = pytest.importorskip("cv2")

from manifest_pressure import gaps, player, video
from manifest_pressure.gaps import (
    PLAN_SIZE,
    Gaps,
    choose_frames,
    decode_gaps,
    encode_gaps,
    gaps_of,
    select_filter,
)

W, H = PLAN_SIZE
needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


def wall(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return cv2.GaussianBlur(rng.integers(0, 255, (H * 2, W * 2), np.uint8), (0, 0), 4)


def frame(luma: np.ndarray) -> np.ndarray:
    return np.vstack([luma, np.full((H // 2, W), 128, np.uint8)])


def sliding(count: int, speed: float, seed: int = 1) -> list[np.ndarray]:
    big = wall(seed)
    return [frame(cv2.warpAffine(big, np.float32([[1, 0, -n * speed], [0, 1, 0]]), (W, H))) for n in range(count)]


# --- The list of gaps ---

def test_gaps_survive_the_tag() -> None:
    g = Gaps(1920, 1080, Fraction(30000, 1001), [0, 0, 0, 4, 4, 2, 7, 0])
    tag = encode_gaps(g)
    assert tag == "MPGAPS:1:1920x1080:30000/1001:0*3.4*2.2.7.0"
    assert decode_gaps(tag) == g


def test_the_tag_of_a_long_film_is_small() -> None:
    rng = np.random.default_rng(3)
    tag = encode_gaps(Gaps(1920, 1080, Fraction(30), [int(x) for x in rng.integers(0, 8, 13_000)]))
    assert len(tag) < 32_000  # 15 minutes, at its most irregular


@pytest.mark.parametrize("tag", [
    "", "MPSCENES:1:0", "MPGAPS:1:", "MPGAPS:1:1920x1080:30/1:", "MPGAPS:1:1920x1080:30/1:9", "MPGAPS:1:1920x1080:30/1:-1",
    "MPGAPS:1:0x0:30/1:1", "MPGAPS:1:1920x1080:30/0:1", "MPGAPS:1:1920x1080:30/1:1*0", "MPGAPS:1:1920x1080:30/1:1*99999999999",
    "MPGAPS:1:1920x1080:30/1:x",
])
def test_a_damaged_tag_is_refused(tag: str) -> None:
    with pytest.raises(ValueError):
        decode_gaps(tag)


def test_gaps_of() -> None:
    assert gaps_of([0, 1, 6, 8], 9) == [0, 4, 1, 0]


# --- Choosing ---

def test_an_easy_scene_loses_most_frames_and_a_wild_one_none() -> None:
    kept, total = choose_frames(sliding(41, 1.0))
    assert total == 41 and kept[0] == 0 and kept[-1] == 40
    assert len(kept) <= 10
    rng = np.random.default_rng(5)
    wild = [frame(cv2.GaussianBlur(rng.integers(0, 255, (H, W), np.uint8), (0, 0), 4)) for _ in range(12)]
    assert choose_frames(wild)[0] == list(range(12))


def test_a_small_thing_that_cannot_be_redrawn_is_not_lost() -> None:
    # A spot of 4% of the picture changes at random on a still wall: the average hardly notices it.
    rng, still = np.random.default_rng(6), sliding(1, 0)[0]
    film = []
    for _ in range(12):
        f = still.copy()
        f[90:144, 200:296] = cv2.GaussianBlur(rng.integers(0, 255, (54, 96), np.uint8), (0, 0), 2)
        film.append(f)
    assert len(choose_frames(film)[0]) == 12


def test_a_limb_that_turns_transparent_is_not_lost() -> None:
    # 2% of the picture: a bar that appears halfway. Painted, it would fade in over seven frames. This
    # happened to a climber's leg while only the worst tenth of the picture was judged.
    film = [f.copy() for f in sliding(9, 0.0)]
    for f in film[4:]:
        f[100:160, 200:240] = 20
    kept = choose_frames(film)[0]
    assert {3, 4} <= set(kept)


def test_a_flash_between_two_frames_is_kept() -> None:
    film = sliding(17, 0.5)
    film[3] = np.clip(film[3].astype(np.int32) + 60, 0, 255).astype(np.uint8)
    assert 3 in choose_frames(film)[0]


def test_nothing_is_dropped_across_a_cut() -> None:
    film = sliding(14, 0.5, seed=1) + sliding(14, 0.5, seed=2)
    kept, _ = choose_frames(film, [14])
    assert {13, 14} <= set(kept)


@pytest.mark.parametrize("count", [0, 1, 2, 3])
def test_very_short_parts(count: int) -> None:
    kept, total = choose_frames(sliding(count, 1.0))
    assert total == count and kept[:1] == [0][:count] and kept[-1:] == ([count - 1] if count else [])


# --- Through ffmpeg ---

@needs_ffmpeg
def test_the_filter_passes_exactly_the_chosen_frames(tmp_path: Path) -> None:
    rng = np.random.default_rng(7)
    kept = sorted({0, 2699, *(int(n) for n in rng.choice(2700, 1100, replace=False))})
    script = tmp_path / "filter.txt"
    script.write_text(select_filter(kept) + ",showinfo", encoding="utf-8")
    log = subprocess.run(["ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "color=s=16x16:r=60:d=45", "-/filter:v", str(script),
                          "-fps_mode", "passthrough", "-f", "null", "-"], capture_output=True, text=True, check=True).stderr
    times = [float(line.split("pts_time:")[1].split()[0]) for line in log.splitlines() if "pts_time:" in line]
    assert [round(t * 60) for t in times] == kept


@pytest.fixture(scope="module")
def film(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Two slow scenes with sound: 10 s at 30 frames a second."""
    folder = tmp_path_factory.mktemp("film")
    size = "s=320x180:r=30:d=5"
    out = folder / "it's a film.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"gradients={size}:speed=0.01:c0=red:c1=blue:seed=1",
                    "-f", "lavfi", "-i", f"gradients={size}:speed=0.01:c0=yellow:c1=green:seed=2", "-f", "lavfi", "-i", "sine=d=10",
                    "-filter_complex", "[0][1]concat=n=2[v]", "-map", "[v]", "-map", "2:a", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)], check=True)
    return out


def counted(path: Path) -> dict:
    return json.loads(subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-show_entries", "stream=codec_type,width,height,r_frame_rate,nb_read_packets",
                                      "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout)["streams"][0]


@needs_ffmpeg
@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
def test_a_film_is_dropped_and_restored_whole(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    from test_pipeline import compress

    small = compress(film, tmp_path, monkeypatch, suffix, v9=True, drop=True)
    plan = gaps.read_gaps(small)
    assert plan is not None and (plan.width, plan.height, plan.rate) == (320, 180, 30)
    assert len(plan.missing) == int(counted(small)["nb_read_packets"]) < 150  # half the frames at most
    assert len(plan.missing) + sum(plan.missing) == 300

    back = tmp_path / f"back{suffix}"
    assert player.restore(small, back) == 300
    stream = counted(back)
    assert (stream["width"], stream["height"], stream["r_frame_rate"], int(stream["nb_read_packets"])) == (320, 180, "30/1", 300)
    assert player.has_sound(back)
    # The same picture at the same moment: compare with the source, frame by frame.
    log = subprocess.run(["ffmpeg", "-hide_banner", "-i", str(back), "-i", str(film), "-lavfi", "psnr", "-f", "null", "-"],
                         capture_output=True, text=True, check=True).stderr
    assert float(log.split("min:")[1].split()[0]) > 28


@needs_ffmpeg
def test_a_list_that_does_not_fit_is_ignored(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from test_pipeline import compress

    small, edited = compress(film, tmp_path, monkeypatch, ".mkv", v9=True, drop=True), tmp_path / "edited.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(small), "-t", "4", "-c", "copy", str(edited)], check=True)
    assert gaps.read_gaps(edited) is not None
    assert player.read_plan(edited) is None
    assert player.verify_playback_headless(edited) == 0


@needs_ffmpeg
def test_a_failed_restore_leaves_nothing_behind(tmp_path: Path) -> None:
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a film")
    with pytest.raises((RuntimeError, OSError, subprocess.CalledProcessError)):
        player.restore(broken, tmp_path / "out.mp4")
    assert [p.name for p in tmp_path.iterdir()] == ["broken.mp4"]


def test_large_pictures_are_stored_smaller() -> None:
    assert "iw/3" in video.shrink_filter(1920, 1080, drop=True)[0]
    assert "iw/3" in video.shrink_filter(1080, 1920, drop=True)[0]
    assert "iw/3" not in video.shrink_filter(1280, 720, drop=True)[0]


def test_reference_frames_stay_within_ten_seconds() -> None:
    times = [float(t) for t in video.keyframe_args({"keys": [3.0], "duration": 30.0, "missing": [0]})[1].split(",")]
    stops = [0.0, *times, 30.0]
    assert 3.0 == pytest.approx(stops[1], abs=0.01)
    assert max(b - a for a, b in zip(stops, stops[1:])) <= 10.01
