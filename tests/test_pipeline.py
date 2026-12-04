"""End-to-end orchestration with detection, ffmpeg and YouTube stubbed out."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

import pytest

from service_upload.config import Config, Paths, YouTubeSettings
from service_upload.detect import Detection, DetectionError
from service_upload.pipeline import Deps, release, run_once
from service_upload.state import StateStore

SUNDAY = "2026-05-03 10-15-02.mp4"  # nominal start 898 s in, clock cut 838 s
MONDAY = "2026-05-04 19-00-00.mp4"
EARLY = "2026-05-03 06-00-00.mp4"
NOW = datetime(2026, 5, 4, 12, 0).timestamp()  # the day after SUNDAY
OLD = NOW - 3600  # mtime an hour before "now"


class FakeUploader:
    def __init__(self, fail_times: int = 0):
        self.calls: list[dict] = []
        self.fail_times = fail_times

    def upload(self, path, *, title, description, tags, category_id):
        if self.fail_times:
            self.fail_times -= 1
            raise RuntimeError("network down")
        assert path.exists()
        self.calls.append({"path": path, "title": title})
        return f"vid{len(self.calls)}"


class Harness:
    def __init__(self, root: Path):
        self.root = root
        self.cfg = Config(
            paths=Paths(
                watch_dir=root / "incoming",
                work_dir=root / "work",
                state_file=root / "state" / "state.json",
                intro_clip=root / "assets" / "intro.mp4",
                preroll_reference=root / "assets" / "preroll.mp4",
            ),
            youtube=YouTubeSettings(client_secrets=root / "cs.json", token=root / "token.json"),
        )
        self.cfg.paths.watch_dir.mkdir(parents=True)
        self.uploader = FakeUploader()
        self.renders: list = []
        self.detections: list = []
        self.detect_calls: list = []
        self.detection = Detection(1100.0, "pre-roll end detected", contrast=0.3)
        self.duration = 5400.0
        self.now = NOW
        self.render_fails = 0
        self.uploader_factory_calls = 0

    def _detect(self, path, reference, *, search_start, search_end, ffmpeg, learn_end=None):
        self.detections.append((path.name, search_start, search_end))
        self.detect_calls.append({"reference": reference, "learn_end": learn_end})
        if isinstance(self.detection, Exception):
            raise self.detection
        return self.detection

    def _render(self, job):
        if self.render_fails:
            self.render_fails -= 1
            raise RuntimeError("ffmpeg exploded")
        self.renders.append(job)
        job.output.parent.mkdir(parents=True, exist_ok=True)
        job.output.write_bytes(b"rendered")

    def _uploader_factory(self, cfg):
        self.uploader_factory_calls += 1
        return self.uploader

    @property
    def deps(self):
        return Deps(
            detect=self._detect,
            render=self._render,
            probe_duration=lambda p, ffprobe: self.duration,
            uploader_factory=self._uploader_factory,
            clock=lambda: self.now,
        )

    def add(self, name: str, size: int = 1000, mtime: float = OLD) -> Path:
        p = self.cfg.paths.watch_dir / name
        p.write_bytes(b"x" * size)
        os.utime(p, (mtime, mtime))
        return p

    def run(self):
        return {o.name: o for o in run_once(self.cfg, self.deps)}

    def state(self, name):
        return StateStore(self.cfg.paths.state_file).get(name)


@pytest.fixture
def h(tmp_path):
    return Harness(tmp_path)


def test_first_sight_waits_then_processes(h):
    h.add(SUNDAY)
    assert h.run()[SUNDAY].status == "waiting"
    assert h.renders == [] and h.uploader.calls == []
    out = h.run()[SUNDAY]
    assert out.status == "done" and out.message == "vid1"
    assert h.state(SUNDAY)["stage"] == "done"
    assert (h.cfg.paths.watch_dir / SUNDAY).exists()  # the original is never moved
    assert not Path(h.state(SUNDAY)["render"]).exists()  # scratch render cleaned up


def test_done_recording_left_in_place_is_not_processed_again(h):
    h.add(SUNDAY)
    h.run()
    h.run()
    for _ in range(3):
        assert h.run()[SUNDAY].status == "done"
    assert len(h.uploader.calls) == 1 and len(h.renders) == 1


def test_backlog_is_skipped_not_uploaded(h):
    h.now = NOW + 30 * 86400  # first install, a month after this recording
    h.add(SUNDAY)
    out = h.run()[SUNDAY]
    assert out.status == "skipped" and "31 days old" in out.message
    h.run()
    assert h.renders == [] and h.uploader.calls == []
    assert h.state(SUNDAY)["stage"] == "skipped"


def test_skipped_recording_can_be_released(h):
    h.now = NOW + 30 * 86400
    h.add(SUNDAY)
    h.run()
    release(h.cfg, SUNDAY, 900.0)
    h.run()
    assert h.renders[0].trim_seconds == 900.0
    assert h.state(SUNDAY)["stage"] == "done"


def test_recent_recording_is_not_skipped(h):
    h.now = NOW + 5 * 86400  # 6 days old: within max_age_days (7)
    h.add(SUNDAY)
    h.run()
    assert h.run()[SUNDAY].status == "done"


def test_growing_file_is_not_processed(h):
    p = h.add(SUNDAY, size=1000)
    h.run()
    p.write_bytes(b"x" * 2000)
    os.utime(p, (OLD, OLD))
    assert h.run()[SUNDAY].status == "waiting"
    assert h.run()[SUNDAY].status == "done"


def test_recent_file_is_not_processed_even_if_stable(h):
    h.add(SUNDAY, mtime=NOW - 60)
    h.run()
    assert h.run()[SUNDAY].status == "waiting"
    h.now = NOW + 3600
    assert h.run()[SUNDAY].status == "done"


def test_empty_file_never_ready(h):
    h.add(SUNDAY, size=0)
    h.run()
    assert h.run()[SUNDAY].status == "waiting"


def test_audio_detection_drives_the_trim(h):
    h.add(SUNDAY)
    h.run()
    h.run()
    (job,) = h.renders
    assert job.trim_seconds == 1100.0 - h.cfg.schedule.audio_pad_seconds
    assert job.intro == h.cfg.paths.intro_clip
    assert h.state(SUNDAY)["trim_source"] == "audio"
    (_name, start, end) = h.detections[0]
    assert start == 0.0 and end == 898.0 + 20 * 60


def test_loop_learned_from_recording_without_a_preroll_file(h):
    h.add(SUNDAY)
    h.run()
    h.run()
    (call,) = h.detect_calls
    assert call["reference"] is None  # no assets/preroll.mp4 in the harness
    assert call["learn_end"] == 838.0  # the clock cut: before it, the recording is pre-roll


def test_preroll_file_used_when_present(h):
    ref = h.cfg.paths.preroll_reference
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_bytes(b"loop")
    h.add(SUNDAY)
    h.run()
    h.run()
    assert h.detect_calls[0]["reference"] == ref


def test_search_window_clamped_to_duration(h):
    h.duration = 1000.0
    h.add(SUNDAY)
    h.run()
    h.run()
    assert h.detections[0][2] == 1000.0


def test_refused_detection_uses_clock(h):
    h.detection = Detection(None, "no strong match")
    h.add(SUNDAY)
    h.run()
    h.run()
    assert h.renders[0].trim_seconds == 838.0
    assert h.state(SUNDAY)["trim_source"] == "clock"


def test_detection_error_uses_clock(h):
    h.detection = DetectionError("reference missing")
    h.add(SUNDAY)
    h.run()
    assert h.run()[SUNDAY].status == "done"
    assert h.renders[0].trim_seconds == 838.0


def test_wild_disagreement_is_held_not_rendered(h):
    h.detection = Detection(898.0 + 40 * 60, "pre-roll end detected", contrast=0.3)
    h.add(SUNDAY)
    h.run()
    assert h.run()[SUNDAY].status == "held"
    assert h.renders == [] and h.uploader.calls == []
    assert h.run()[SUNDAY].status == "held"  # stays held


def test_non_sunday_gets_intro_and_colour_but_no_trim(h):
    h.add(MONDAY)
    h.run()
    assert h.run()[MONDAY].status == "done"
    (job,) = h.renders
    assert job.trim_seconds == 0
    assert job.intro == h.cfg.paths.intro_clip
    assert h.detections == []  # no detection when no trim applies


def test_absurdly_early_is_held_then_released(h):
    h.add(EARLY)
    h.run()
    assert h.run()[EARLY].status == "held"
    assert h.renders == []
    release(h.cfg, EARLY, 4.5 * 3600)
    assert h.run()[EARLY].status == "done"
    assert h.renders[0].trim_seconds == 4.5 * 3600
    assert h.detections == []


def test_cut_past_end_of_recording_is_held(h):
    h.detection = Detection(None, "no audio")
    h.duration = 500.0  # clock cut would be 838 s
    h.add(SUNDAY)
    h.run()
    assert h.run()[SUNDAY].status == "held"


def test_non_matching_files_ignored_entirely(h):
    h.add("notes.txt")
    h.add("random stream.mp4")
    h.add("2026-05-03 10-15-02.mkv")
    h.run()
    assert h.run() == {}
    assert StateStore(h.cfg.paths.state_file).items() == []
    assert (h.cfg.paths.watch_dir / "random stream.mp4").exists()


def test_crash_mid_upload_reenters_without_rerender(h):
    h.uploader.fail_times = 1
    h.add(SUNDAY)
    h.run()
    out = h.run()[SUNDAY]
    assert out.error
    assert h.state(SUNDAY)["stage"] == "rendered"
    assert len(h.renders) == 1
    assert h.run()[SUNDAY].status == "done"
    assert len(h.renders) == 1  # not rendered again
    assert len(h.uploader.calls) == 1


def test_finished_upload_never_repeated(h):
    h.add(SUNDAY)
    h.run()
    h.run()
    # The same file shows up again in the watch folder.
    h.add(SUNDAY)
    for _ in range(3):
        h.run()
    assert len(h.uploader.calls) == 1
    assert len(h.renders) == 1


def test_crash_after_upload_before_cleanup_does_not_reupload(h, monkeypatch):
    import service_upload.pipeline as pl

    h.add(SUNDAY)
    h.run()
    real_finish = pl._finish
    monkeypatch.setattr(pl, "_finish", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    for _ in range(5):  # beyond max_attempts
        h.run()
    assert h.state(SUNDAY)["stage"] == "uploaded"  # never held once uploaded
    monkeypatch.setattr(pl, "_finish", real_finish)
    assert h.run()[SUNDAY].status == "done"
    assert len(h.uploader.calls) == 1


def test_missing_render_is_rerendered(h):
    h.uploader.fail_times = 1
    h.add(SUNDAY)
    h.run()
    h.run()  # rendered, upload failed
    Path(h.state(SUNDAY)["render"]).unlink()
    assert h.run()[SUNDAY].status == "waiting"
    assert h.run()[SUNDAY].status == "done"
    assert len(h.renders) == 2


def test_repeated_render_failure_holds(h):
    h.render_fails = 10
    h.add(SUNDAY)
    h.run()
    for _ in range(h.cfg.watch.max_attempts):
        h.run()
    assert h.state(SUNDAY)["stage"] == "held"
    assert "failed" in h.state(SUNDAY)["reason"]


def test_one_bad_file_does_not_block_others(h):
    h.add(SUNDAY)
    h.add(MONDAY)
    h.run()
    h.render_fails = 1  # first file alphabetically (SUNDAY) fails
    out = h.run()
    assert out[SUNDAY].error
    assert out[MONDAY].status == "done"


def test_uploader_not_built_when_nothing_to_upload(h):
    h.add(SUNDAY)
    h.run()
    assert h.uploader_factory_calls == 0


def test_title_from_date(h):
    h.add(SUNDAY)
    h.run()
    h.run()
    assert h.uploader.calls[0]["title"] == "Sunday Service – May 3, 2026"
