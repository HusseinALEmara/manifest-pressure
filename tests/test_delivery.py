"""What is handed over is whole, and never larger than the source.

Each test pins down a fault found in the review of 8.3.0 (2026-12-20)."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

from manifest_pressure import audio, delivery, gaps, image, video

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")


class QuietDash:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def ffmpeg(*args: object) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True)


@pytest.fixture(scope="module")
def film(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Two scenes of 24 s: long enough to be split into several chunks."""
    out = tmp_path_factory.mktemp("film") / "film.mkv"
    ffmpeg("-filter_complex", "testsrc2=s=128x72:r=25:d=24[a];testsrc2=s=128x72:r=25:d=24,negate[b];[a][b]concat=n=2",
           "-c:v", "libx264", "-preset", "ultrafast", out)
    return out


def compress(src: Path, dst: Path, monkeypatch: pytest.MonkeyPatch, resume: bool = False) -> tuple[int, int]:
    monkeypatch.setattr(video, "REGISTRY_FILE", dst.parent / "jobs.json")
    return video.compress_chunked_resumable(src, dst, False, 10, 50, "48k", False, mode="cpu", dash=QuietDash(),
                                            res_mon=video.ResourceMonitor(), display_label="test", resume=resume, workers=1)


def test_a_source_that_grows_in_the_other_container_is_kept_as_it_was(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    made, dst = tmp_path / "joined.mp4", tmp_path / "out.mp4"
    dst.write_bytes(b"an older result")
    made.write_bytes(b"x" * (film.stat().st_size + 1))
    real = video.subprocess.run

    def copy_grows(cmd, *a, **k):
        res = real(cmd, *a, **k)
        if cmd[0] == "ffmpeg":
            with open(cmd[-1], "ab") as f:
                f.write(b"x" * film.stat().st_size)
        return res

    monkeypatch.setattr(video.subprocess, "run", copy_grows)
    final = video.deliver_smaller(film, made, dst)
    assert final == tmp_path / "out.mkv" and final.read_bytes() == film.read_bytes()
    assert not dst.exists()  # an older result must not pass for this one
    assert delivery.delivered(dst) == final


def test_a_source_the_other_container_cannot_hold_is_kept_as_it_was(tmp_path: Path) -> None:
    src, made, dst = tmp_path / "film.webm", tmp_path / "joined.mp4", tmp_path / "out.mp4"
    src.write_bytes(b"not a film")
    made.write_bytes(b"x" * 100)
    assert video.deliver_smaller(src, made, dst).read_bytes() == src.read_bytes()


def test_keeping_the_source_never_touches_the_source(tmp_path: Path) -> None:
    src = tmp_path / "film.mkv"
    src.write_bytes(b"film")
    assert delivery.keep_source(src, tmp_path / "film.mp4") == src
    assert src.read_bytes() == b"film"


@pytest.mark.parametrize("damage", ["missing", "cut short"])
def test_an_incomplete_film_is_never_delivered(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str) -> None:
    dst = tmp_path / "out.mp4"
    real_join = video.join_chunks

    def join(list_file: Path, *a, **k) -> None:
        if "joined" in str(a[1]):
            last = sorted(list_file.parent.glob("seg_*.mkv"))[-1]
            if damage == "missing":
                last.unlink()
            else:
                last.write_bytes(last.read_bytes()[: last.stat().st_size // 2])
        real_join(list_file, *a, **k)
        if "joined" in str(a[1]):
            joined_without_error.append(True)

    # The damage comes after the chunks were checked: only counting the pictures can see it.
    joined_without_error: list[bool] = []
    monkeypatch.setattr(video, "join_chunks", join)
    with pytest.raises(SystemExit):
        compress(film, dst, monkeypatch)
    assert joined_without_error, "ffmpeg itself reported the damage"
    assert not dst.exists() and film.exists()


def test_a_damaged_chunk_is_made_again_and_only_that_one(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    dst = tmp_path / "out.mp4"
    real = video.damaged_chunks

    def break_one(entries, work_dir):
        path = work_dir / entries[0]["seg_file"]
        path.write_bytes(path.read_bytes()[:-50])
        return real(entries, work_dir)

    monkeypatch.setattr(video, "damaged_chunks", break_one)
    with pytest.raises(SystemExit):
        compress(film, dst, monkeypatch)
    assert "1 finished chunk(s) were damaged" in capsys.readouterr().err and not dst.exists()
    left = {p.name for p in tmp_path.glob(".mp_work_*/seg_*.mkv")}
    assert left and "seg_00000.mkv" not in left

    monkeypatch.setattr(video, "damaged_chunks", real)
    compress(film, dst, monkeypatch, resume=True)
    assert video.count_pictures(dst) == video.count_pictures(film) == 1200


def test_another_film_under_the_same_name_is_another_job(tmp_path: Path) -> None:
    src = tmp_path / "film.mp4"
    src.write_bytes(b"one")
    first = video.source_mark(src)
    assert video.source_mark(src) == first
    src.write_bytes(b"other")
    assert video.source_mark(src) != first
    os.utime(src, (1, 1))
    assert video.source_mark(src) == [5, 1]


def test_the_backup_downloader_names_the_real_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def offline(*_a, **_k):
        raise OSError("[Errno 28] No space left on device")

    monkeypatch.setitem(sys.modules, "pytubefix", types.SimpleNamespace(YouTube=offline))
    found, reason = video._try_pytubefix_download("https://youtu.be/x", tmp_path, "x", QuietDash())
    assert found is None and video.is_disk_full_error(reason)


def test_a_hostile_list_of_gaps_is_refused() -> None:
    good = gaps.encode_gaps(gaps.Gaps(64, 36, gaps.Fraction(25), [0, 1, 0]))
    head = good.rsplit(":", 1)[0] if ":" in good else good
    with pytest.raises(ValueError):
        gaps.decode_gaps(f"{head}:0*20000000")


def test_an_image_or_sound_that_would_grow_is_kept(tmp_path: Path) -> None:
    picture, sound = tmp_path / "dot.png", tmp_path / "beep.opus"
    ffmpeg("-f", "lavfi", "-i", "color=red:s=8x8", "-frames:v", "1", picture)
    ffmpeg("-f", "lavfi", "-i", "sine=f=440:d=2", "-c:a", "libopus", "-b:a", "6k", sound)
    before, after = image.compress_one_image(picture, tmp_path / "dot_compressed.avif", 34, False)
    assert before == after and (tmp_path / "dot_compressed.png").read_bytes() == picture.read_bytes()
    assert not (tmp_path / "dot_compressed.avif").exists()
    before, after = audio.compress_one_audio(sound, tmp_path / "beep_compressed.opus", "64k", "audio")
    assert before == after and (tmp_path / "beep_compressed.opus").read_bytes() == sound.read_bytes()
