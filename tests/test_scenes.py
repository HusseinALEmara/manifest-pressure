"""Tests for the scene index, the chunk plan and lossless scene cutting."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from manifest_pressure import scenes

FPS = 30
TIMES = [i / FPS for i in range(100 * FPS)]  # 100 s of video


def test_index_round_trip_keeps_milliseconds() -> None:
    starts = [0.0, 3.733, 8.233, 605.5, 3600.001]
    assert scenes.decode_scene_index(scenes.encode_scene_index(starts)) == starts


def test_index_is_tiny() -> None:
    starts = [i * 6.9 for i in range(130)]  # a 15-minute video with a cut every 7 s
    assert len(scenes.encode_scene_index(starts)) < 600


@pytest.mark.parametrize("tag", ["", "MPTRACK:abc", "MPSCENES:1:0.-5", "MPSCENES:1:0.?"])
def test_damaged_index_is_refused(tag: str) -> None:
    with pytest.raises(ValueError):
        scenes.decode_scene_index(tag)


def test_cuts_snap_to_real_frames_and_flashes_are_dropped() -> None:
    got = scenes.snap_to_frames([5.01, 5.2, 9.99], TIMES)
    assert got == [0.0, TIMES[150], TIMES[300]]


def test_chunks_cover_everything_once_and_begin_on_scenes() -> None:
    starts = scenes.snap_to_frames([12.0, 27.0, 41.0, 58.0, 80.0], TIMES)
    chunks = scenes.plan_chunks(starts, TIMES, end=100.0)
    assert [c["start"] for c in chunks] == pytest.approx([0.0, 27.0, 58.0])
    for a, b in zip(chunks, chunks[1:]):
        assert a["start"] + a["duration"] == pytest.approx(b["start"])
    assert sum(c["duration"] for c in chunks) == pytest.approx(100.0)
    assert chunks[0]["keys"] == pytest.approx([12.0])
    assert chunks[2]["keys"] == pytest.approx([22.0])


def test_a_video_with_one_long_scene_is_still_split() -> None:
    chunks = scenes.plan_chunks([0.0], TIMES, end=100.0)
    assert len(chunks) == 3
    assert all(c["duration"] <= scenes.MAX_CHUNK_SEC for c in chunks)
    assert sum(c["duration"] for c in chunks) == pytest.approx(100.0)


def test_scene_numbers() -> None:
    assert scenes.parse_scene_numbers("2,5-7", 9) == [2, 5, 6, 7]
    for bad in ("0", "10", "5-3", "x"):
        with pytest.raises(ValueError):
            scenes.parse_scene_numbers(bad, 9)


def test_scene_times_are_read_from_filter_output() -> None:
    assert scenes.parse_scene_times("frame:1 pts:9\nlavfi.scd.time=3.733\nlavfi.scd.time=8\n") == [3.733, 8.0]


# --- With real ffmpeg: three flat scenes of different colours ---

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


@pytest.fixture(scope="module")
def three_scenes(tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("v") / "src.mp4"
    parts = [f"testsrc2=s=320x180:r=30:d={d},hue=h={h}:b={b}[v{i}]" for i, (d, h, b) in enumerate([(2, 0, 0), (3, 90, 3), (2, 200, -3)])]
    graph = ";".join(parts) + ";[v0][v1][v2]concat=n=3[v];sine=f=440:d=7[a]"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(out)], check=True)
    return out


@needs_ffmpeg
def test_real_cuts_are_found(three_scenes: Path) -> None:
    times = scenes.frame_times(three_scenes)
    assert len(times) == 210
    assert times[0] == pytest.approx(0.0, abs=0.001)
    assert scenes.snap_to_frames(scenes.detect_scene_cuts(three_scenes), times) == pytest.approx([0.0, 2.0, 5.0], abs=0.002)
