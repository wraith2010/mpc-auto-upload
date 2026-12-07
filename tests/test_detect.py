"""Detection against synthetic audio with a known transition point.

The reference and the recordings go through different lossy codecs at
different bitrates and sample rates, so nothing here compares identical bytes.
"""

from __future__ import annotations

import numpy as np
import pytest

from service_upload import detect
from tests.conftest import LOOP_SECONDS, SELF_PREROLL, SELF_PREROLL_LONG, TRANSITION

TOLERANCE = 1.5  # seconds


def run(audio_dir, ffmpeg_exe, name, **kw):
    return detect.find_preroll_end(audio_dir / f"{name}.mp4", audio_dir / "reference.mp4", ffmpeg=ffmpeg_exe, **kw)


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
    return round(seconds * detect.FRAME_RATE)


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


# --- learning the loop from the recording -----------------------------------


def learn(audio_dir, ffmpeg_exe, name, learn_end, **kw):
    return detect.find_preroll_end(audio_dir / f"{name}.mp4", None, ffmpeg=ffmpeg_exe, learn_end=learn_end, **kw)


def test_learns_loop_from_recording(audio_dir, ffmpeg_exe):
    det = learn(audio_dir, ffmpeg_exe, "cycles", learn_end=60.0)
    assert det.found, det.reason
    assert abs(det.end_seconds - SELF_PREROLL) <= TOLERANCE
    assert abs(det.loop_seconds - LOOP_SECONDS) < 0.1
    assert "learned from the recording" in det.reason


def test_learned_loop_is_the_loop_not_a_multiple(audio_dir, ffmpeg_exe):
    det = learn(audio_dir, ffmpeg_exe, "many_cycles", learn_end=140.0)
    assert det.found, det.reason
    assert abs(det.loop_seconds - LOOP_SECONDS) < 0.1
    assert abs(det.end_seconds - SELF_PREROLL_LONG) <= TOLERANCE


def test_learning_window_too_short_refuses(audio_dir, ffmpeg_exe):
    det = learn(audio_dir, ffmpeg_exe, "cycles", learn_end=30.0)  # under two loops
    assert not det.found and "too short to learn" in det.reason


def test_no_repeating_audio_refuses(audio_dir, ffmpeg_exe):
    det = learn(audio_dir, ffmpeg_exe, "live_only", learn_end=90.0)
    assert not det.found and "no repeating pre-roll" in det.reason


def test_lag_similarity_matches_brute_force():
    rng = np.random.default_rng(0)
    f = rng.normal(size=(300, detect.N_MELS)).astype(np.float32)
    f /= np.linalg.norm(f, axis=1, keepdims=True)
    fast = detect._lag_similarity(f, 50)
    for lag in (0, 1, 17, 50):
        brute = np.mean(np.sum(f[: 300 - lag] * f[lag:], axis=1))
        assert abs(fast[lag] - brute) < 1e-6


def test_worship_music_after_the_preroll_is_not_taken_for_it():
    """As in a real service: pre-roll at 0.97, then speech (0.5) and stretches of music (0.8)."""
    from service_upload import detect

    def block(seconds, level):
        rng = np.random.default_rng(seconds)
        return np.clip(level + rng.normal(0, 0.01, round(seconds * detect.FRAME_RATE)), 0, 1)

    scores = np.concatenate([block(900, 0.97), block(400, 0.5), block(195, 0.8), block(300, 0.5)])
    assert detect.decide(scores).end_seconds > 1400  # the split alone lands between speech and music
    assert detect.decide(scores, 0.0, detect.MIN_LEARNED_THRESHOLD).end_seconds == pytest.approx(900, abs=1)


def test_learning_window_holds_two_cycles_of_the_real_loop():
    """The church's loop is 5:00; a 10-minute window, less the skipped start, is just too short for two."""
    from service_upload import detect

    usable = min(detect.LEARN_MAX_SECONDS, 830) - detect.LEARN_SKIP_SECONDS  # 10:15 start, clock cut at ~13:50
    assert usable / detect.MIN_CYCLES > 300 * 1.05
