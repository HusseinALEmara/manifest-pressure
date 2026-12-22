"""What is kept sharp, what is softened, and who does it."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from manifest_pressure import focus, video

np = pytest.importorskip("numpy")
needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")


@pytest.mark.parametrize("size", [(1920, 1080), (3840, 2160), (1080, 1920), (1280, 720), (640, 360), (854, 480)])
@pytest.mark.parametrize("crf", [50, 57, 63])
def test_every_step_is_smaller_than_the_one_before(size: tuple[int, int], crf: int) -> None:
    steps = focus.ladder(*size, crf, 63)
    assert steps[0] == (0, crf, 0.6) and len(set(steps)) == len(steps) and all(crf <= look.crf <= 63 for look in steps)
    made = [(-look.size(*size)[0], look.crf, look.soft) for look in steps]
    assert all(a[0] <= b[0] and a[2] <= b[2] and (a[1] <= b[1] or a[0] < b[0]) for a, b in zip(made, made[1:]))
    w, h = steps[-1].size(*size)
    assert min(w, h) == min(720, *size) and w % 2 == h % 2 == 0 and abs(w / h - size[0] / size[1]) < 0.01


def walk(step: int, moves: bool, skin: bool = False, somebody: bool = True):
    """Leaves that rush past behind somebody in the middle whom the camera follows."""
    w, h = focus.MAP_SIZE
    leaves = np.random.default_rng(1).integers(20, 235, (h // 4 + 1, w // 4 + 60), np.uint8).repeat(4, 0).repeat(4, 1)
    at = step * 3 if moves else 0
    luma = leaves[:h, at:at + w].copy()
    if somebody:
        luma[60:, 125:195] = np.random.default_rng(2).integers(60, 160, (h - 60, 70), np.uint8)
    return luma, np.full((h, w), 105 if skin else 128, np.uint8), np.full((h, w), 150 if skin else 128, np.uint8)


def look_at(**how) -> np.ndarray:
    eye = focus.Attention()
    for step in range(10):
        seen = eye.see(*walk(step, **how))
    return seen / 255


def test_whom_the_camera_follows_stays_sharp() -> None:
    seen = look_at(moves=True)
    assert seen[80:170, 135:185].mean() > 0.9
    assert seen[:, :50].mean() < 0.1 and seen[:, -50:].mean() < 0.1


def test_the_softening_grows_with_the_distance_from_the_person() -> None:
    row = look_at(moves=True)[120]
    left = row[:140][::-1]  # from the person outwards
    assert all(a >= b - 0.01 for a, b in zip(left, left[1:])), "never sharper further away"
    assert np.abs(np.diff(row)).max() < 0.06, "no line where the softening begins"
    assert left[20] > 0.6 and left[-1] < 0.05


def test_a_place_without_anybody_is_softened_only_a_little() -> None:
    seen = look_at(moves=True, somebody=False)
    assert seen.min() > 0.75 and np.median(seen) < 0.9


def test_nothing_is_softened_before_a_camera_that_stands_still() -> None:
    assert look_at(moves=False).min() > 0.99


def test_skin_stays_sharp_near_the_middle() -> None:
    assert look_at(moves=True, skin=True)[40:140, 100:220].mean() > 0.9


@pytest.fixture(scope="module")
def piece(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("focus") / "film.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=25:d=3,scroll=h=0.01,format=yuv420p",
                    "-c:v", "libx264", "-crf", "5", "-preset", "ultrafast", str(out)], check=True)
    return out


@needs_ffmpeg
@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize("graphics", [True, False])
def test_both_processors_keep_every_picture_and_soften_only_the_surroundings(piece: Path, tmp_path: Path, graphics: bool, deep: bool) -> None:
    if graphics and not focus.graphics_prepares(tmp_path, deep):
        pytest.skip("no graphics processor prepares pictures here")
    assert focus.write_maps(["-i", str(piece)], tmp_path / "maps.mkv", 3.0)
    half = f"geq=lum='if(lt(X,{focus.MAP_SIZE[0] // 2}),255,0)':cb='if(lt(X,{focus.MAP_SIZE[0] // 4}),255,0)':cr='if(lt(X,{focus.MAP_SIZE[0] // 4}),255,0)'"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", "maps.mkv", "-vf", half, "-c:v", "ffv1", "half.mkv"], cwd=tmp_path, check=True)

    def prepare(soft: float) -> np.ndarray:
        made = (480, 270)
        kernel = focus.write_kernel(tmp_path, (640, 360), made, soft) if graphics else ""
        out = subprocess.run(["ffmpeg", "-v", "error", *(focus.DEVICE if graphics else ()), "-i", str(piece), "-i", "half.mkv", "-filter_complex",
                              focus.filters("[0:v]", "[1:v]", (640, 360), made, soft, kernel, deep) + ";[film]format=gray[out]", "-map", "[out]", "-f", "rawvideo", "-"],
                             cwd=tmp_path, capture_output=True, check=True).stdout
        return np.frombuffer(out, np.uint8).reshape(-1, 270, 480).astype(float)

    plain = focus.filters("[0:v]", "", (640, 360), (480, 270), 0.0) + ";[film]format=gray[out]"
    sharp = np.frombuffer(subprocess.run(["ffmpeg", "-v", "error", "-i", str(piece), "-filter_complex", plain, "-map", "[out]", "-f", "rawvideo", "-"],
                                         capture_output=True, check=True).stdout, np.uint8).reshape(-1, 270, 480).astype(float)
    soft = prepare(2.0)
    assert len(soft) == len(sharp) == 75
    left, right = np.abs(soft - sharp)[:, :, :220].mean(), np.abs(soft - sharp)[:, :, 260:].mean()
    assert left < 3.0 and right > 2 * left


@needs_ffmpeg
def test_a_film_filmed_upright_keeps_its_shape(piece: Path, tmp_path: Path) -> None:
    turned = tmp_path / "turned.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-display_rotation", "90", "-i", str(piece), "-c", "copy", str(turned)], check=True)
    assert video.shown_size(turned, 640, 360) == (360, 640)
    assert video.shown_size(piece, 640, 360) == (640, 360)


def test_the_question_says_what_to_enter() -> None:
    assert "path" in video.FILM_QUESTION.lower() and "link" in video.FILM_QUESTION.lower()
