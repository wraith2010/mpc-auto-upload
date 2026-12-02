"""Detection against synthetic audio with a known transition point.

The reference and the recordings go through different lossy codecs at
different bitrates and sample rates, so nothing here compares identical bytes.
"""

from __future__ import annotations

import numpy as np
import pytest

from service_upload import detect
from tests.conftest import TRANSITION

TOLERANCE = 1.5  # seconds


def run(audio_dir, ffmpeg_exe, name, **kw):
    return detect.find_preroll_end(
        audio_dir / f"{name}.mp4", audio_dir / "reference.mp4", ffmpeg=ffmpeg_exe, **kw
    )


def test_finds_transition_cut_mid_loop(audio_dir, ffmpeg_exe):
    det = run(audio_dir, ffmpeg_exe, "recording")
    assert det.found, det.reason
    assert abs(det.end_seconds - TRANSITION) <= TOLERANCE
    assert det.run_seconds >= detect.MIN_RUN_SECONDS


def test_offset_search_window_reports_absolute_time(audio_dir, ffmpeg_exe):
    det = run(audio_dir, ffmpeg_exe, "recording", search_start=15.0, search_end=110.0)
    assert det.found, det.reason
    assert abs(det.end_seconds - TRANSITION) <= TOLERANCE


def test_refuses_live_audio_only(audio_dir, ffmpeg_exe):
    det = run(audio_dir, ffmpeg_exe, "live_only")
    assert not det.found
    assert det.end_seconds is None


def test_refuses_preroll_for_entire_window(audio_dir, ffmpeg_exe):
    det = run(audio_dir, ffmpeg_exe, "preroll_only")
    assert not det.found


def test_refuses_when_window_ends_before_transition(audio_dir, ffmpeg_exe):
    # Same recording, but the window only covers pre-roll.
    det = run(audio_dir, ffmpeg_exe, "recording", search_start=2.0, search_end=45.0)
    assert not det.found


def test_refuses_preroll_run_too_short(audio_dir, ffmpeg_exe):
    det = run(audio_dir, ffmpeg_exe, "short_preroll")
    assert not det.found
    assert "too short" in det.reason


def test_missing_file_raises(audio_dir, ffmpeg_exe, tmp_path):
    with pytest.raises(detect.DetectionError):
        detect.find_preroll_end(tmp_path / "nope.mp4", audio_dir / "reference.mp4", ffmpeg=ffmpeg_exe)


# --- Pure decision logic (no audio) -----------------------------------------


def frames(seconds):
    return int(round(seconds * detect.FRAME_RATE))


def test_decide_on_clean_step():
    scores = np.concatenate([np.full(frames(60), 0.9), np.full(frames(60), 0.3)]).astype(np.float32)
    det = detect.decide(scores, start=100.0)
    assert det.found
    assert abs(det.end_seconds - 160.0) < 0.1


def test_decide_bridges_short_dropout():
    scores = np.concatenate(
        [np.full(frames(15), 0.9), np.full(frames(0.5), 0.3), np.full(frames(15), 0.9), np.full(frames(60), 0.3)]
    ).astype(np.float32)
    det = detect.decide(scores)
    assert det.found
    assert abs(det.end_seconds - 30.5) < 0.2


def test_decide_refuses_uniform_scores():
    rng = np.random.default_rng(0)
    assert not detect.decide(rng.normal(0.5, 0.03, frames(120)).astype(np.float32)).found
