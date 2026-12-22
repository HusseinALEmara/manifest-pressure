"""End to end on a real file: every frame kept, scenes marked, no drift, scenes cut without re-encoding."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from manifest_pressure import delivery, gaps, gpu, scenes, video

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")

# Five scenes; 50 s in all, so the work is split and the joins are tested too.
SCENE_LENGTHS = [8, 9, 11, 7, 15]
SCENE_STARTS = [0, 8, 17, 28, 35]


class QuietDash:
    def __getattr__(self, _name):
        return lambda *a, **k: None


def packets(path: Path, stream: str = "v:0") -> list[dict]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", stream, "-show_entries", "packet=pts_time,flags",
                          "-of", "json", str(path)], capture_output=True, text=True, check=True).stdout
    return sorted(json.loads(out)["packets"], key=lambda p: float(p["pts_time"]))


def frame_hashes(path: Path) -> list[str]:
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough", "-f", "framemd5", "-"],
                         capture_output=True, text=True, check=True).stdout
    return [ln.split(",")[-1].strip() for ln in out.splitlines() if ln and not ln.startswith("#")]


@pytest.fixture(scope="module")
def source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # An apostrophe in the path: the chunk list must quote it.
    out = tmp_path_factory.mktemp("it's") / "src.mp4"
    graph = ";".join(f"testsrc2=s=256x144:r=30000/1001:d={d},hue=h={i * 70}:b={(-1) ** i * 3}[v{i}]" for i, d in enumerate(SCENE_LENGTHS))
    graph += ";" + "".join(f"[v{i}]" for i in range(len(SCENE_LENGTHS))) + f"concat=n={len(SCENE_LENGTHS)}[v];sine=f=440:d=50[a]"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(out)], check=True)
    return out


def compress(source: Path, out_dir: Path, monkeypatch: pytest.MonkeyPatch, suffix: str = ".mp4", **engine: bool) -> Path:
    monkeypatch.setattr(video, "REGISTRY_FILE", out_dir / "jobs.json")
    dst = out_dir / f"out{suffix}"
    video.compress_chunked_resumable(source, dst, engine.pop("v8", False), 10, 50, "48k", False, mode="cpu",
                                     dash=QuietDash(), res_mon=video.ResourceMonitor(), display_label="test", workers=2, **engine)
    return dst


@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
def test_full_quality_engine(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    dst = compress(source, tmp_path, monkeypatch, suffix)
    want, got = packets(source), packets(dst)

    # No frame lost or doubled at a join, and the last frame has not drifted.
    assert len(got) == len(want)
    for a, b in zip(want, got):
        assert float(a["pts_time"]) == pytest.approx(float(b["pts_time"]), abs=0.003)

    # The sound keeps its length too.
    assert float(packets(dst, "a:0")[-1]["pts_time"]) == pytest.approx(float(packets(source, "a:0")[-1]["pts_time"]), abs=0.05)

    # Every scene start is in the index, and a reference frame really sits on it.
    index = scenes.read_scene_index(dst)
    assert index == pytest.approx(SCENE_STARTS, abs=0.08)
    keys = [float(p["pts_time"]) for p in got if "K" in p["flags"]]
    for start in index:
        assert min(abs(k - start) for k in keys) < 0.003

    assert not (tmp_path / ".mp_work_src").exists()
    assert [p.name for p in tmp_path.iterdir() if p.suffix == suffix] == [dst.name]


def test_a_cut_scene_has_exactly_the_frames_of_the_compressed_file(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    dst = compress(source, tmp_path, monkeypatch)
    index, times, hashes = scenes.read_scene_index(dst), [float(p["pts_time"]) for p in packets(dst)], frame_hashes(dst)
    for n in (2, 3, 5):
        clip = tmp_path / f"clip{n}.mp4"
        stop = index[n] if n < len(index) else None
        scenes.cut_scene(dst, clip, index[n - 1], stop)
        inside = [h for t, h in zip(times, hashes) if t > index[n - 1] - 0.01 and (stop is None or t < stop - 0.01)]
        assert frame_hashes(clip) == inside


def test_an_interrupted_job_continues_with_its_own_plan(source: Path, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    first, _, _, _ = video.build_or_load_queues(source, tmp_path / "o.mp4", work, 50.0, resume=False)
    again, done, _, _ = video.build_or_load_queues(source, tmp_path / "o.mp4", work, 50.0, resume=True)
    assert [(i["start"], i["keys"]) for i in again["items"]] == [(i["start"], i["keys"]) for i in first["items"]]
    assert done["completed"] == []


def test_engine_10_keeps_every_frame_and_dropping_stays_in_time(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    want = packets(source)
    assert len(packets(compress(source, tmp_path / "a", monkeypatch, v10=True))) == len(want)
    dropped = packets(compress(source, tmp_path / "b", monkeypatch, v9=True, drop=True))
    assert len(dropped) <= len(want)
    assert float(dropped[-1]["pts_time"]) <= float(want[-1]["pts_time"]) + 0.003
    # The numbers in the file account for every frame of the source, over all the joins.
    plan = gaps.read_gaps(tmp_path / "b" / "out.mp4")
    assert plan is not None and str(plan.rate) == "30000/1001"
    assert len(plan.missing) == len(dropped) and len(plan.missing) + sum(plan.missing) == len(want)


def test_only_a_noisy_source_is_denoised_by_engine_10(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Stop(Exception):
        pass

    seen: list[list[str]] = []

    def record(cmd: list[str], *_a, **_k) -> None:
        seen.append(cmd)
        raise Stop

    monkeypatch.setattr(gpu.SizeTrial, "smallest", lambda _self, looks, *_a: looks[0])  # an easy film: nothing has to be given up
    monkeypatch.setattr(video, "encode_chunk", record)
    monkeypatch.setattr(video, "REGISTRY_FILE", tmp_path / "jobs.json")
    for bps, filtered in ((4_000_000, False), (40_000_000, True)):
        monkeypatch.setattr(video, "probe_source_codec_and_bitrate", lambda *_a, bps=bps: ("h264", bps, 1920, 1080, 30.0))
        with pytest.raises(SystemExit):
            video.compress_chunked_resumable(source, tmp_path / "o.mp4", False, None, 42, "48k", False, mode="cpu",
                                             dash=QuietDash(), res_mon=video.ResourceMonitor(), display_label="t", workers=1, v10=True)
        assert ("hqdn3d" in " ".join(seen[-1])) is filtered
        assert seen[-1][seen[-1].index("-preset") + 1] == "6"


@pytest.mark.parametrize(("engine", "normal", "quick"), [("v10", ("6", "56"), ("8", "57")), ("v9", ("4", "62"), ("6", "62")), ("v7", ("8", "48"), ("8", "48"))])
def test_fast_changes_only_the_search_and_keeps_the_size(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                         engine: str, normal: tuple, quick: tuple) -> None:
    seen: list[list[str]] = []

    def record(cmd: list[str], *_a, **_k) -> None:
        seen.append(cmd)
        raise KeyError("enough")

    monkeypatch.setattr(gpu.SizeTrial, "smallest", lambda _self, looks, *_a: looks[0])  # an easy film: nothing has to be given up
    monkeypatch.setattr(video, "encode_chunk", record)
    monkeypatch.setattr(video, "REGISTRY_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(video, "probe_source_codec_and_bitrate", lambda *_a: ("vp9", 4_300_000, 1920, 1080, 30.0))
    for fast in (False, True):
        with pytest.raises(SystemExit):
            video.compress_chunked_resumable(source, tmp_path / "o.mp4", False, None, 42, "48k", True, mode="cpu", dash=QuietDash(),
                                             res_mon=video.ResourceMonitor(), display_label="t", workers=1, fast=fast, **({engine: True} if engine != "v7" else {}))
        (saved,) = video.load_registry().values()
        assert saved["fast"] is (fast and engine != "v7")  # a paused film remembers how it was begun
    assert [tuple(c[c.index(o) + 1] for o in ("-preset", "-crf")) for c in seen] == [normal, quick]


def test_a_paused_film_goes_on_at_its_own_speed(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Settings may have changed in between: the finished parts must not be thrown away without a question."""
    monkeypatch.setattr(video, "REGISTRY_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(video, "inputs_root", lambda: tmp_path / "in")
    monkeypatch.setattr(video, "results_root", lambda: tmp_path / "out")
    jobs: list[tuple] = []
    monkeypatch.setattr(video, "run_job", lambda job, _dash, _mon, resume, _plan, **_k: jobs.append((job, resume)) or (1, 1))
    args = video.build_parser().parse_args([str(source)])

    def start(**plan: object) -> tuple:
        video.compress_input(str(source), args, video.Plan(mode="cpu", **plan), QuietDash(), video.ResourceMonitor())
        return jobs[-1][0]["fast"], jobs[-1][0]["shift"], jobs[-1][1]

    assert start() == (True, 0, False)
    video.upsert_job({**jobs[-1][0], "preset": 8, "last_seg": 1, "total_segs": 3})
    assert start(fast=False, shift=3) == (True, 0, True)


def test_engine_10_strength() -> None:
    size = (1920, 1080, 30.0)
    assert video.compute_anti_bloat_params("vp9", 4_300_000, 42, *size)[0] == 48
    assert video.compute_anti_bloat_params("vp9", 4_300_000, 42, *size, v10=True)[0] == 56
    assert video.compute_anti_bloat_params("vp9", 4_300_000, 38, *size, v10=True)[0] == 38  # the user's own choice wins
    assert video.compute_anti_bloat_params("vp9", 4_300_000, 42, *size, v9=True)[0] == 62
    assert video.compute_anti_bloat_params("vp9", 4_300_000, 42, *size, v9=True, drop=True)[0] == 50


@pytest.mark.parametrize("codec", ["h264", "vp9", "av1", ""])
@pytest.mark.parametrize("bps", [0, 100_000, 1_000_000, 2_500_000, 5_000_000, 10_000_000, 80_000_000])
def test_the_strength_is_one_the_encoder_accepts(codec: str, bps: int) -> None:
    for engine in ({"v9": True}, {"v10": True}, {"v9": True, "drop": True}, {}):
        assert 20 <= video.compute_anti_bloat_params(codec, bps, 42, 1920, 1080, 30.0, **engine)[0] <= 63


def test_engine_9_pays_for_a_still_background_once_per_shot() -> None:
    def shots(duration: float, *cuts: float) -> list[float]:
        args = video.keyframe_args({"keys": list(cuts), "duration": duration}, once_per_shot=True)
        return [round(float(t)) for t in args[1].split(",")] if args else []

    assert shots(20.02) == []  # not one more on the last frame before the next cut
    assert shots(45.0) == [15, 30]
    assert shots(36.0, 12.0) == [12]

    def longest(**engine: bool) -> int:
        args = video.build_video_encoder_args(4, 62, fps=30.0, **engine)
        return int(args[args.index("-g") + 1])

    assert longest(v9=True) == 45 * 30  # a whole chunk: keyframe_args decides
    assert longest(v10=True) == 300


def test_engine_9_keeps_every_frame_and_is_made_for_every_player(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "hd.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=1", "-c:v", "libx264", "-preset", "ultrafast",
                    str(source)], check=True)
    (tmp_path / "out").mkdir()
    dst = compress(source, tmp_path / "out", monkeypatch, v9=True)
    assert len(packets(dst)) == 30
    assert video.probe_source_codec_and_bitrate(dst, 1.0)[2:4] == (1600, 900)
    assert gaps.read_gaps(dst) is None
    assert video.shrink_filter(1080, 1920) == video.shrink_filter(1920, 1080)
    assert "iw/3" in video.shrink_filter(3840, 2160)[0] and "iw/3" in video.shrink_filter(1920, 1080, drop=True)[0]
    assert video.shrink_filter(1280, 720) == ["scale=trunc(iw/2)*2:trunc(ih/2)*2"]


@pytest.mark.parametrize("suffix", [".mp4", ".mkv"])
def test_the_result_is_never_larger_than_the_source(tmp_path: Path, suffix: str) -> None:
    source = tmp_path / "tiny.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=320x180:d=1", "-c:v", "libx264", "-crf", "45", str(source)], check=True)
    made, dst = tmp_path / f"joined{suffix}", tmp_path / f"out{suffix}"
    made.write_bytes(b"x" * (source.stat().st_size + 1))
    video.deliver_smaller(source, made, dst)
    assert frame_hashes(dst) == frame_hashes(source)  # the original picture, untouched
    made.write_bytes(b"x")
    video.deliver_smaller(source, made, dst)
    assert dst.read_bytes() == b"x"
    assert delivery.kept_note(100, 10) == "" and "original was kept" in delivery.kept_note(100, 100)


def test_a_job_is_never_continued_with_other_settings(source: Path, tmp_path: Path) -> None:
    def queues(settings: dict) -> dict:
        return video.build_or_load_queues(source, tmp_path / "o.mp4", tmp_path, 1.0, True, settings=settings)[1]

    nine, ten = {"v9": True, "v10": False}, {"v9": False, "v10": True}
    first = queues(nine)
    for item in json.loads((tmp_path / "work_queue.json").read_text(encoding="utf-8"))["items"]:
        shutil.copy(source, tmp_path / item["seg_file"])
        first["completed"].append({"idx": item["idx"], "seg_file": item["seg_file"], "duration": item["duration"], "start": item["start"]})
    (tmp_path / "completed_queue.json").write_text(json.dumps(first), encoding="utf-8")
    assert len(queues(nine)["completed"]) == len(first["completed"]) > 0  # the same settings continue
    assert queues(ten)["completed"] == []  # others start afresh


def test_hidden_frames_of_a_cut_source_are_not_encoded(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Cutting by copying starts at the reference frame before the cut and hides the frames in between.
    # They were once counted as visible: the first chunk grew longer and its last frames came twice.
    clip = tmp_path / "clip.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-ss", "3.5", "-i", str(source), "-c", "copy", str(clip)], check=True)
    assert any("D" in p["flags"] for p in packets(clip))
    (tmp_path / "out").mkdir()
    dst = compress(clip, tmp_path / "out", monkeypatch)
    assert len(frame_hashes(dst)) == len(frame_hashes(clip))
    log = subprocess.run(["ffmpeg", "-v", "info", "-i", str(dst), "-i", str(clip), "-lavfi", "[0:v][1:v]psnr=stats_file=-", "-f", "null", "-"],
                         capture_output=True, text=True, check=True).stdout
    scores = [float(ln.split("psnr_y:")[1].split()[0]) for ln in log.splitlines() if "psnr_y:" in ln]
    assert len(scores) == len(frame_hashes(clip))
    assert min(scores) > 20  # one frame out of step scores about 12 at a scene change


def test_scene_marks_stay_right_when_the_picture_starts_after_the_sound(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    late = tmp_path / "late.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-itsoffset", "0.4", "-i", str(source), "-i", str(source), "-map", "0:v", "-map", "1:a",
                    "-c", "copy", str(late)], check=True)
    (tmp_path / "out").mkdir()
    dst = compress(late, tmp_path / "out", monkeypatch)
    keys = [float(p["pts_time"]) for p in packets(dst) if "K" in p["flags"]]
    index = scenes.read_scene_index(dst)
    assert len(index) == len(SCENE_STARTS)
    for start in index:
        assert min(abs(k - start) for k in keys) < 0.003


def test_the_preview_encodes_the_sound_only_once(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Up to 8.3.1 all of the sound was encoded again after every chunk: a fifth of the time on a real film.
    chunk = tmp_path / "seg_00000.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-t", "20", "-i", str(source), "-an", "-c:v", "copy", str(chunk)], check=True)
    done = [{"idx": 0, "seg_file": chunk.name, "duration": 20.0}]
    made = video.update_live_preview(done, tmp_path, tmp_path / "out.mp4", source)
    assert made is not None and abs(float(packets(made, "a:0")[-1]["pts_time"]) - 20.0) < 0.1
    commands: list[list[str]] = []
    real = video.subprocess.run
    monkeypatch.setattr(video.subprocess, "run", lambda cmd, *a, **k: commands.append(cmd) or real(cmd, *a, **k))
    assert video.update_live_preview(done, tmp_path, tmp_path / "out.mp4", source) == made
    assert len(commands) == 1 and "aac" not in commands[0]


def test_the_preview_of_a_silent_film(tmp_path: Path) -> None:
    silent = tmp_path / "seg_00000.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=128x72:d=2", "-c:v", "libx264", str(silent)], check=True)
    made = video.update_live_preview([{"idx": 0, "seg_file": silent.name, "duration": 2.0}], tmp_path, tmp_path / "out.mp4", silent)
    assert made is not None and video.count_pictures(made) == 50
