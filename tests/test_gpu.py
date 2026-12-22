"""The graphics processor: used only where it was proved, and never able to spoil a film.

No test needs a graphics processor. Those that would are run against the processor's own encoder under
another name, so the same paths are covered on every computer."""
from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from manifest_pressure import focus, gpu, scenes, video

needs_ffmpeg = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
AV1 = gpu.Encoder("av1_test", "av1", ("-cq", "{q}"), "p010le")
HEVC = gpu.Encoder("hevc_test", "hevc", ("-cq", "{q}"), "nv12")


class QuietDash:
    def __init__(self) -> None:
        self.seen: list[dict] = []

    def update(self, **values: object) -> None:
        self.seen.append(values)

    def __getattr__(self, _name):
        return lambda *a, **k: None


@pytest.fixture(autouse=True)
def fresh():
    gpu.adapters.cache_clear()
    gpu.find_encoder.cache_clear()
    yield
    gpu.adapters.cache_clear()
    gpu.find_encoder.cache_clear()


@pytest.fixture(scope="module")
def film(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Two scenes of 24 s: several chunks."""
    out = tmp_path_factory.mktemp("film") / "film.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-filter_complex",
                    "testsrc2=s=128x72:r=25:d=24[a];testsrc2=s=128x72:r=25:d=24,negate[b];[a][b]concat=n=2,format=yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast", str(out)], check=True)
    return out


# --- Who does what ---

H264 = gpu.Encoder("h264_test", "h264", ("-cq", "{q}"), "nv12")


def share(monkeypatch: pytest.MonkeyPatch, mode: str, encoder: gpu.Encoder | None, reader: str | None, names=("Some GPU",)) -> gpu.Share:
    monkeypatch.setattr(gpu, "adapters", lambda: names)
    monkeypatch.setattr(gpu, "find_encoder", lambda: encoder)
    monkeypatch.setattr(gpu, "find_reader", lambda *_a: reader)
    return gpu.share_work(mode, Path("x"), 60.0, "vp9", "yuv420p")


def test_automatic_tries_every_writer_that_has_a_chance(monkeypatch: pytest.MonkeyPatch) -> None:
    assert share(monkeypatch, "auto", AV1, "d3d11va")[:2] == (AV1, "d3d11va")
    assert share(monkeypatch, "auto", HEVC, None).encoder is HEVC
    assert share(monkeypatch, "auto", H264, "d3d11va")[:2] == (None, "d3d11va")


def test_by_hand(monkeypatch: pytest.MonkeyPatch) -> None:
    assert share(monkeypatch, "gpu", H264, None).encoder is H264
    assert not share(monkeypatch, "cpu", AV1, "d3d11va").used


def test_the_screen_says_why_the_graphics_processor_does_not_write() -> None:
    assert gpu.role_of(None, None, "vp9") == "rests" and gpu.role_of(None, "d3d11va", "h264") == "reads the source (H.264)"
    assert "4.9 decibels" in gpu.why_not(HEVC, 600.0, gpu.Fit(37.0, 0.95, 4.94))
    assert "too short" in gpu.why_not(HEVC, 20.0, None) and "failed the trial" in gpu.why_not(HEVC, 600.0, None)
    assert "cannot write" in gpu.why_not(None, 600.0, None)


@pytest.mark.parametrize(("mode", "encoder", "losses", "gpu_writes", "processor_writes", "mate"), [
    ("auto", AV1, {"av1_test": 1.0}, True, True, ""),  # one format: the engine itself is the partner
    ("auto", AV1, {"av1_test": 2.0}, False, True, ""),
    ("auto", HEVC, {"hevc_test": 1.0, "libx265": 1.4}, True, True, "libx265"),
    ("auto", HEVC, {"hevc_test": 1.0, "libx265": 1.9}, True, False, ""),  # the partner must keep up too
    ("auto", HEVC, {"hevc_test": 5.0}, False, True, ""),
    ("both", HEVC, {"hevc_test": 5.0, "libx265": 1.9}, True, True, "libx265"),  # the user's own wish
    ("both", H264, {"h264_test": 9.0}, True, False, ""),  # x264 cannot get that small
    ("both", AV1, {}, False, True, ""),  # it failed the trial: never without one
    ("gpu", HEVC, {"hevc_test": 5.0}, True, False, ""),
])
def test_who_writes(mode: str, encoder: gpu.Encoder, losses: dict, gpu_writes: bool, processor_writes: bool, mate: str) -> None:
    got = gpu.choose_writers(mode, encoder, lambda e: gpu.Fit(33.0, 0.95, losses[e.name]) if e.name in losses else None)
    assert (got.gpu, got.processor, got.mate) == (gpu_writes, processor_writes, mate)
    assert gpu.Writers.from_settings(got.as_settings(encoder), encoder) == got._replace(fit=None)  # and a paused film remembers it
    if gpu_writes:
        assert gpu.Writers.from_settings(got.as_settings(encoder), None) is None  # the card is gone: begin again


def test_the_slower_one_leaves_the_last_parts_to_the_faster_one() -> None:
    assert gpu.better_left(60, 30, 0.2, 1.0)  # 60 s of work against 150 s
    assert not gpu.better_left(600, 30, 0.2, 1.0)
    assert not gpu.better_left(60, 30, 1.0, 0.2)  # the faster one never leaves: somebody must do it
    assert not gpu.better_left(60, 30, 0.0, 1.0) and not gpu.better_left(60, 30, 0.2, 0.0)  # nothing is known yet


def test_a_computer_without_one(monkeypatch: pytest.MonkeyPatch) -> None:
    for mode in gpu.MODES:
        got = share(monkeypatch, mode, None, None, names=())
        assert not got.used and got.role


# --- Trying it out ---

def test_every_candidate_is_proved_before_it_is_used_and_the_best_one_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    tried: list[list[str]] = []

    def works(cmd: list[str]) -> bool:
        tried.append(cmd)
        return "hevc_nvenc" in cmd and "p7" not in cmd  # an old card: no AV1, and not the finest options

    listed = "".join(f" V....D {e.name}  x\n" for e in gpu._candidates())
    monkeypatch.setattr(gpu.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, listed, ""))
    monkeypatch.setattr(gpu, "adapters", lambda: ("NVIDIA GeForce GTX 960",))
    monkeypatch.setattr(gpu, "_writes_film", works)
    found = gpu.find_encoder()
    assert found is not None and found.name == "hevc_nvenc" and "p7" not in found.options
    assert [c[c.index("-c:v") + 1] for c in tried] == [
        "av1_nvenc", "av1_nvenc", *(["av1_d3d12va"] if sys.platform == "win32" else []), "av1_vulkan", "hevc_nvenc", "hevc_nvenc"]  # no other maker's


def test_a_driver_that_hangs_counts_as_unable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpu, "PROBE_SEC", 0.5)
    began = time.monotonic()
    assert not gpu._writes_film([sys.executable, "-c", "import time; time.sleep(30)"])
    assert time.monotonic() - began < 10


def test_ending_well_without_a_film_is_not_proof() -> None:
    assert not gpu._writes_film([sys.executable, "-c", "pass"])
    assert gpu._writes_film([sys.executable, "-c", "print('x' * 2000)"])
    assert not gpu._writes_film([sys.executable, "-c", "print('x' * 2000); raise SystemExit(1)"])


@needs_ffmpeg
def test_an_encoder_without_its_graphics_processor_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpu, "adapters", lambda: ())
    found = gpu.find_encoder()
    monkeypatch.undo()
    known = " ".join(gpu.adapters()).lower()
    assert found is None or not known or any(w in f"{known} " for w in gpu._VENDORS.get(found.name.split("_")[1], ("",)))


def test_quality_numbers_fit_every_encoder() -> None:
    for encoder in gpu._candidates():
        for quality in (10, 27, 38, 51):
            args = gpu.encoder_args(encoder, quality, 300)
            assert "{q}" not in " ".join(args)
            number = int(args[args.index(next(o for o in encoder.options if o == "{q}")) + 1]) if "{q}" in args else None
            assert number is None
    plain = gpu.Encoder("av1_amf", "av1", ("-qp_i", "{q}"), "p010le", 5.0)
    assert gpu.encoder_args(plain, 34, 300)[3] == "170"
    apple = gpu.Encoder("hevc_videotoolbox", "hevc", ("-q:v", "{q}"), "nv12", -1.0)
    assert int(gpu.encoder_args(apple, 27, 300)[3]) > int(gpu.encoder_args(apple, 31, 300)[3])  # Apple: higher is better


@needs_ffmpeg
def test_a_reader_is_accepted_only_if_every_picture_is_the_same(film: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = gpu._read_hash
    monkeypatch.setattr(gpu, "_READERS", {gpu._system(): (("fake", "fake"),)})
    monkeypatch.setattr(gpu, "reader_args", lambda _r: [])
    monkeypatch.setattr(gpu, "reader_filter", lambda p: f"format={p}")
    assert gpu.find_reader(film, 48.0, "yuv420p") == "fake"
    monkeypatch.setattr(gpu, "reader_filter", lambda p: f"eq=brightness=0.02,format={p}")  # a driver that is a little off
    assert gpu.find_reader(film, 48.0, "yuv420p") is None
    monkeypatch.setattr(gpu, "_read_hash", lambda *a: ("", 0))
    assert gpu.find_reader(film, 48.0, "yuv420p") is None
    monkeypatch.setattr(gpu, "_read_hash", real)
    assert gpu.find_reader(film, 48.0, "yuv444p") is None


# --- At the size of the engine ---

X265 = gpu.Encoder("libx265", "hevc", ("-preset", "ultrafast", "-crf", "{q}", "-x265-params", "log-level=error"), "yuv420p")


@needs_ffmpeg
def test_the_trial_never_goes_over_the_size_of_the_engine(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpu, "SAMPLE_SHARE", 0.2)
    engine = video.build_video_encoder_args(10, 50, v10=True, fps=25)
    with gpu.SizeTrial(film, 48.0, ["scale=128:72"], engine, 250, tmp_path) as trial:
        fit = trial.try_out(X265)
        again = trial.try_out(gpu.MATES["hevc"])  # a second writer is measured against the same pieces
        assert again is not None and again.loss_db < fit.loss_db
    assert fit is not None and 0.5 < fit.size <= gpu.SIZE_AIM[1]
    assert fit.loss_db > gpu.MAX_LOSS_DB and not fit.good  # the fastest x265 is far behind SVT-AV1
    # The engine against itself: the same size costs (almost) nothing.
    same = gpu.Encoder("libsvtav1", "av1", ("-preset", "10", "-crf", "{q}", "-svtav1-params", engine[engine.index("-svtav1-params") + 1]), "yuv420p10le")
    with gpu.SizeTrial(film, 48.0, [], engine, 250, tmp_path) as trial:
        fit = trial.try_out(same)
    assert fit is not None and fit.size <= gpu.SIZE_AIM[1] and fit.good
    assert not list(tmp_path.iterdir())


LOOKS = [focus.Look(0, crf, 0.0) for crf in (57, 59, 61, 63)]


@pytest.mark.parametrize(("sizes", "seen", "chosen"), [
    ((90, 70, 40, 30), 70.0, 61),  # the first that is small enough
    ((90, 80, 70, 60), 70.0, 63),  # none is: the smallest there is
    ((40, 30, 20, 10), 70.0, 57),  # small enough at once
    ((40, 30, 20, 10), 99.0, 63),  # small, but better than any eye needs: smaller still
    ((40, 30, 20, 10), None, 57),  # this ffmpeg cannot measure
    ((0, 0, 0, 0), 70.0, 63),  # nothing could be written: never the largest file
])
def test_every_film_becomes_as_small_as_it_should_be(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sizes, seen, chosen: int) -> None:
    def write(_self, args: list[str], out: Path, _limit, *_more) -> int:
        size = sizes[(int(args[0]) - 57) // 2]
        out.write_bytes(b"x" * size)
        return size

    monkeypatch.setattr(gpu.SizeTrial, "_write", write)
    monkeypatch.setattr(gpu.SizeTrial, "_seen", lambda *_a: seen)
    monkeypatch.setattr(focus, "write_maps", lambda *_a: False)
    with gpu.SizeTrial(tmp_path / "film.mp4", 1440.0, [], ["57"], 250, tmp_path) as trial:
        assert trial.smallest(LOOKS, (1280, 720), 50 / 12, 84.0, lambda look: [str(look.crf)]).crf == chosen
        assert trial.engine_args == [str(chosen)]
        assert trial.target in (0, sizes[(chosen - 57) // 2])  # the other writers are held to the size of this one
    assert not list(tmp_path.iterdir())


@needs_ffmpeg
def test_the_size_is_found_on_real_pictures(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpu, "SAMPLE_SHARE", 0.2)
    looks = [focus.Look(0, 20, 0.0), focus.Look(0, 30, 1.0), focus.Look(36, 40, 1.3)]

    def engine(crf: int) -> list[str]:
        return video.build_video_encoder_args(10, crf, v10=True, fps=25)

    with gpu.SizeTrial(film, 48.0, ["hqdn3d"], engine(20), 250, tmp_path) as trial:
        assert trial.smallest(looks, (128, 72), 1.0, 200.0, lambda look: engine(look.crf)) == looks[-1]
        assert trial.try_out(X265).size <= gpu.SIZE_AIM[1]  # the others write the same small, softened pictures
        assert probe_size(trial.by_engine) == (64, 36)
        assert trial.smallest(looks, (128, 72), 1e9, 200.0, lambda look: engine(look.crf)) == looks[0]
        if "libvmaf" in subprocess.run(["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True).stdout:
            fine = trial._seen(trial.by_engine, (256, 144))
            trial._write(engine(63), trial.made, None)
            assert 0 <= trial._seen(trial.made, (256, 144)) < fine <= 100
    assert not list(tmp_path.iterdir())


def probe_size(path: Path) -> tuple[int, int]:
    return tuple(video.probe_source_codec_and_bitrate(path, 1.0)[2:4])


@needs_ffmpeg
@pytest.mark.parametrize("graphics", [True, False])
def test_a_paused_film_goes_on_the_way_it_was_begun(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, graphics: bool) -> None:
    if graphics and not focus.graphics_prepares(tmp_path, False):
        pytest.skip("no graphics processor prepares pictures here")
    monkeypatch.setattr(video, "REGISTRY_FILE", tmp_path / "jobs.json")
    # these tests pretend the graphics processor is used, so run as on a strong device;
    # the weak-device rule has its own tests in test_device_scan.py
    monkeypatch.setattr(video, "is_weak_device", lambda _hw: False)
    monkeypatch.setattr(scenes, "MAX_CHUNK_SEC", 6)
    monkeypatch.setattr(gpu, "share_work", lambda *_a: gpu.Share(None, None, "off"))
    asked, made, real = [], [], video.encode_chunk

    def smallest(_self, looks, size, rate, goal, _args, by_graphics, deep) -> focus.Look:
        asked.append((looks[0].crf, size, goal, by_graphics))
        return focus.Look(36, 63, 1.2)

    def encode(cmd, *a):
        if len(made) == 1 and len(asked) == 1 and not resumed:
            raise video.Stopped
        made.append((cmd[cmd.index("-crf") + 1], "program_opencl" in " ".join(cmd)))
        return real(cmd, *a)

    dash = QuietDash()

    def go(dst: str, shift: int | None = 0, crf: int = 42, resume: bool = False) -> None:
        video.compress_chunked_resumable(film, tmp_path / dst, False, 12, crf, "48k", True, mode="auto" if graphics else "cpu", dash=dash,
                                         res_mon=video.ResourceMonitor(), display_label="t", workers=1, v10=True, shift=shift, resume=resume)

    monkeypatch.setattr(gpu.SizeTrial, "smallest", smallest)
    monkeypatch.setattr(video, "encode_chunk", encode)
    resumed = False
    with pytest.raises(SystemExit):
        go("out.mp4")
    resumed = True
    go("out.mp4", resume=True)
    assert len(asked) == 1 and asked[0][1:] == ((128, 72), video.GOALS["balanced"][1], graphics)  # no second trial
    assert made == [("63", graphics)] * 2  # every part, before and after the pause
    if graphics:  # the screen and the report say what it did
        assert any("makes every picture ready" in job.task for seen in dash.seen for job in seen.get("jobs", []))
        assert dash.report.work[1].task == "made every picture ready"
    assert probe_size(tmp_path / "out.mp4") == (64, 36) and video.count_pictures(tmp_path / "out.mp4") == 1200
    made.clear()
    for dst, shift, crf in (("exact.mp4", None, 50), ("asked.mp4", 0, 45)):  # the user's word stands
        go(dst, shift, crf)
    assert len(asked) == 1 and "63" not in {crf for crf, _ in made}


@needs_ffmpeg
def test_the_processor_prepares_when_the_graphics_processor_fails(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(video, "REGISTRY_FILE", tmp_path / "jobs.json")
    monkeypatch.setattr(video, "is_weak_device", lambda _hw: False)  # as on a strong device
    monkeypatch.setattr(gpu, "share_work", lambda *_a: gpu.Share(None, None, "off"))
    monkeypatch.setattr(focus, "graphics_prepares", lambda *_a: True)
    monkeypatch.setattr(focus, "KERNEL", "this is no program")
    monkeypatch.setattr(gpu.SizeTrial, "smallest", lambda *_a: focus.Look(36, 63, 1.2))
    video.compress_chunked_resumable(film, tmp_path / "out.mp4", False, 12, 42, "48k", True, mode="auto", dash=QuietDash(),
                                     res_mon=video.ResourceMonitor(), display_label="t", workers=1, v10=True)
    assert video.count_pictures(tmp_path / "out.mp4") == 1200


def test_no_trial_where_it_would_cost_more_than_it_can_save() -> None:
    assert gpu.sample_pieces(30.0) == []
    for minutes in (2, 24, 180):
        pieces = gpu.sample_pieces(minutes * 60.0)
        assert len(pieces) == 3 and sum(length for _, length in pieces) <= min(12.0, minutes * 3.0) + 1e-6


@needs_ffmpeg
def test_a_writer_that_fails_the_trial_is_not_used(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gpu, "SAMPLE_SHARE", 0.2)
    broken = gpu.Encoder("no_such_encoder", "av1", ("-cq", "{q}"), "nv12")
    with gpu.SizeTrial(film, 48.0, [], ["-c:v", "libx264", "-preset", "ultrafast"], 250, tmp_path) as trial:
        assert trial.try_out(broken) is None


@needs_ffmpeg
@pytest.mark.parametrize(("mode", "loss", "made"), [("auto", 1.0, "hevc"), ("auto", 5.0, "av1"), ("gpu", 5.0, "hevc")])
def test_who_writes_after_the_trial(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, loss: float, made: str) -> None:
    compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), mode, gpu.Fit(40.0, 0.95, loss))
    assert codec(tmp_path / "out.mp4") == made


@needs_ffmpeg
def test_a_paused_film_is_continued_by_whoever_began_it_without_a_new_trial(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, made = video.encode_chunk, []

    def pauses(cmd, *a):
        if made:
            raise KeyError("paused")
        made.append(cmd)
        return real(cmd, *a)

    monkeypatch.setattr(video, "encode_chunk", pauses)
    with pytest.raises(SystemExit):
        compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"))
    monkeypatch.setattr(video, "encode_chunk", real)

    def no_trial(_encoder):
        raise AssertionError("a second trial")

    compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), trial=no_trial, resume=True)
    assert codec(tmp_path / "out.mp4") == "hevc" and video.count_pictures(tmp_path / "out.mp4") == 48 * 25


# --- Both together ---

MATE = gpu.Encoder("libx265", "hevc", ("-preset", "superfast", "-crf", "{q}", "-x265-params", "log-level=error:bframes=0:ref=1:ctu=32"), "yuv420p")


def slowly(real, names: tuple[str, ...]):
    """Both writers get a share, however fast this computer is."""
    made: list[str] = []

    def encode(cmd, *a):
        kind = next((n for n in names if n in " ".join(cmd)), "other")
        made.append(kind)
        time.sleep(0.6)
        return real(cmd, *a)

    return encode, made


@needs_ffmpeg
def test_both_processors_share_one_film_and_no_picture_is_spoiled(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    encode, made = slowly(video.encode_chunk, ("ultrafast", "superfast"))
    monkeypatch.setattr(video, "encode_chunk", encode)
    monkeypatch.setattr(scenes, "MAX_CHUNK_SEC", 6)
    kept: list[list[str]] = []
    real_join = video.join_chunks

    def join(list_file, src, out, *a, **k):
        if out.name.startswith("joined"):
            kept.append([h for p in sorted(out.parent.glob("seg_*.mkv")) for h in video.first_pictures(p, 99)])
        return real_join(list_file, src, out, *a, **k)

    monkeypatch.setattr(video, "join_chunks", join)
    dash = compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), "both")
    assert {"ultrafast", "superfast"} <= set(made) and mark(tmp_path / "out.mp4") == "hev1"  # descriptions inside the stream
    assert video.first_pictures(tmp_path / "out.mp4", 99) == kept[0] and len(kept[0]) == 48 * 25  # every picture as its writer made it
    assert all(w.parts > 0 and w.seconds > 0 for w in dash.report.work) and sum(w.film for w in dash.report.work) == pytest.approx(48, abs=0.1)


@needs_ffmpeg
def test_when_the_graphics_processor_fails_its_partner_goes_on_and_nothing_is_lost(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    encode, made = slowly(video.encode_chunk, ("ultrafast", "superfast"))

    def breaks(cmd, *a):
        if "ultrafast" in cmd and "ultrafast" in made:
            raise video.EncodeFailed("the driver was reset")
        return encode(cmd, *a)

    monkeypatch.setattr(video, "encode_chunk", breaks)
    monkeypatch.setattr(scenes, "MAX_CHUNK_SEC", 6)
    dash = compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), "both")
    assert video.count_pictures(tmp_path / "out.mp4") == 48 * 25 and made.count("ultrafast") == 1
    assert not any("Starting again" in str(d.get("status")) for d in dash.seen)


@needs_ffmpeg
def test_parts_that_do_not_fit_together_never_become_a_film(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without its own description in the stream every second part was decoded wrongly, and ffmpeg said nothing."""
    parts = []
    for name, encoder, extra in (("a", X265, []), ("b", MATE, []), ("c", X265, gpu.SELF_DESCRIBED), ("d", MATE, gpu.SELF_DESCRIBED)):
        parts.append(tmp_path / f"{name}.mkv")
        subprocess.run(["ffmpeg", "-v", "error", "-t", "3", "-i", str(film), *gpu.encoder_args(encoder, 30, 250), *extra, str(parts[-1])], check=True)
    assert not video.fit_together(parts[0], parts[1], tmp_path) and video.fit_together(parts[2], parts[3], tmp_path)

    encode, _made = slowly(video.encode_chunk, ())
    monkeypatch.setattr(video, "encode_chunk", encode)
    monkeypatch.setattr(scenes, "MAX_CHUNK_SEC", 6)
    monkeypatch.setattr(video, "fit_together", lambda *_a: False)
    compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), "both")
    assert codec(tmp_path / "out.mp4") == "av1" and video.count_pictures(tmp_path / "out.mp4") == 48 * 25


# --- When it fails in the middle of a film ---

def compress(film: Path, dst: Path, monkeypatch: pytest.MonkeyPatch, share: gpu.Share, mode: str = "auto",
             fit: gpu.Fit | None = gpu.Fit(40.0, 0.95, 0.5), trial=None, resume: bool = False) -> QuietDash:  # noqa: B008
    monkeypatch.setattr(video, "REGISTRY_FILE", dst.parent / "jobs.json")
    # these tests pretend the graphics processor is used, so run as on a strong device;
    # the weak-device rule has its own tests in test_device_scan.py
    monkeypatch.setattr(video, "is_weak_device", lambda _hw: False)
    monkeypatch.setattr(gpu, "share_work", lambda mode, *_a: gpu.Share(None, None, "off") if mode == "cpu" else share)
    monkeypatch.setitem(gpu.MATES, "hevc", MATE)
    monkeypatch.setattr(gpu.SizeTrial, "try_out", lambda _self, encoder: (trial or (lambda _e: fit))(encoder))
    monkeypatch.setattr(gpu, "reader_args", lambda _r: [])
    monkeypatch.setattr(gpu, "reader_filter", lambda p: f"format={p}")
    dash = QuietDash()
    video.compress_chunked_resumable(film, dst, False, 12, 50, "48k", True, mode=mode, dash=dash,
                                     res_mon=video.ResourceMonitor(), display_label="t", workers=1, resume=resume)
    return dash


def codec(path: Path) -> str:
    return video.probe_source_codec_and_bitrate(path, 48.0)[0]


def mark(path: Path) -> str:
    return subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_tag_string", "-of", "csv=p=0", str(path)],
                          capture_output=True, text=True, check=True).stdout.strip()


@needs_ffmpeg
def test_the_graphics_processor_writes_a_whole_film(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, "fake", "reads and writes HEVC"), "gpu")
    assert mark(tmp_path / "out.mp4") == "hvc1"  # the one Apple's players accept
    assert codec(tmp_path / "out.mp4") == "hevc"
    assert video.count_pictures(tmp_path / "out.mp4") == 48 * 25
    assert len(scenes.read_scene_index(tmp_path / "out.mp4")) == 2


@needs_ffmpeg
def test_a_writer_that_fails_half_way_is_replaced_for_the_whole_film(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = video.encode_chunk, []

    def breaks(cmd, *a):
        calls.append(cmd)
        if "libx265" in cmd and len(calls) > 1:
            raise video.EncodeFailed("the driver was reset")
        return real(cmd, *a)

    monkeypatch.setattr(video, "encode_chunk", breaks)
    dash = compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), "gpu")
    assert codec(tmp_path / "out.mp4") == "av1"  # not one chunk of the other format is left in it
    assert video.count_pictures(tmp_path / "out.mp4") == 48 * 25
    assert any("Starting again with the engine alone" in str(d.get("status")) for d in dash.seen)


@needs_ffmpeg
@pytest.mark.parametrize("full", [False, True])
def test_when_both_writers_fail_the_engine_itself_takes_over_unless_the_disk_is_full(
        film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, full: bool) -> None:
    real, calls = video.encode_chunk, []

    def breaks(cmd, *a):
        calls.append(cmd)
        if "libx265" in cmd and len(calls) > 1:
            raise video.EncodeFailed("cannot write")
        return real(cmd, *a)

    monkeypatch.setattr(video, "encode_chunk", breaks)
    if full:
        monkeypatch.setattr(video, "DISK_FULL", 10**18)
        with pytest.raises(SystemExit):
            compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), "both")
        assert list(tmp_path.glob(".mp_work*/seg_*.mkv"))  # the finished part is kept for the next time
        return
    compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(X265, None, "writes HEVC"), "both")
    assert codec(tmp_path / "out.mp4") == "av1" and video.count_pictures(tmp_path / "out.mp4") == 48 * 25


@needs_ffmpeg
def test_a_reader_that_loses_pictures_is_replaced_and_the_part_is_done_again(film: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real, calls = video.encode_chunk, []

    def loses(cmd, *a):
        calls.append(cmd)
        if len(calls) == 1:
            cmd = [*cmd[:-1], "-frames:v", "10", cmd[-1]]
        return real(cmd, *a)

    monkeypatch.setattr(video, "encode_chunk", loses)
    compress(film, tmp_path / "out.mp4", monkeypatch, gpu.Share(None, "fake", "reads"))
    assert calls[0][-1] == calls[1][-1]  # the same part, again
    assert "-vf" in calls[0] and "-vf" not in calls[1]  # and without the graphics processor from then on
    assert video.count_pictures(tmp_path / "out.mp4") == 48 * 25


@needs_ffmpeg
def test_the_scene_scan_survives_a_reader_that_fails(film: Path) -> None:
    told: list[float] = []
    assert scenes.detect_scene_cuts(film, (["-hwaccel_output_format", "nonsense"], "hwdownload"), told.append) == [24.0]
    assert told and told == sorted(told)


# --- How busy it is ---

def test_load_is_that_of_the_busiest_engine_over_all_programs() -> None:
    samples = [("pid_1_luid_0x0_0xF1_phys_0_eng_0_engtype_3D", 20.0), ("pid_2_luid_0x0_0xF1_phys_0_eng_0_engtype_3D", 15.0),
               ("pid_2_luid_0x0_0xF1_phys_0_eng_1_engtype_VideoDecode", 30.0)]
    assert gpu.busiest_engine(samples) == 35.0
    assert gpu.busiest_engine([]) == 0.0
    assert gpu.busiest_engine([("pid_1_luid_a", 70.0), ("pid_2_luid_a", 70.0)]) == 100.0


def test_the_maker_is_known_without_any_tool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "renderD128" / "device").mkdir(parents=True)
    (tmp_path / "renderD128" / "device" / "vendor").write_text("0x8086\n")
    monkeypatch.setattr(gpu.shutil, "which", lambda _n: None)
    monkeypatch.setattr(gpu, "Path", lambda _p: tmp_path)
    names = tuple(gpu._linux_adapters())
    assert names == ("Intel graphics processor",)
    monkeypatch.undo()
    assert gpu._worth_trying(gpu.Encoder("av1_qsv", "av1", (), ""), names) and not gpu._worth_trying(gpu.Encoder("av1_nvenc", "av1", (), ""), names)


def test_reading_what_the_tools_of_linux_and_macos_print() -> None:
    def printed(text: str, pattern: str) -> float | None:
        return gpu._number([sys.executable, "-c", f"print({text!r})"], pattern)

    assert printed("7, 63, 12", r"(\d+)") == 63.0
    assert printed('"Device Utilization %"=41,"Renderer Utilization %"=40', r'"Device Utilization %"=(\d+)') == 41.0
    assert printed("nothing", r"(\d+)") is None


def test_the_meter_never_raises() -> None:
    meter = gpu.GpuMeter()
    value = meter.read()
    assert value is None or 0.0 <= value <= 100.0
    meter._source, meter._last = (lambda: (_ for _ in ()).throw(OSError("gone"))), (0.0, 50.0)
    assert meter.read() is None
