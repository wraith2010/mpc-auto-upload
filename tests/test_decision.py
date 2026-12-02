"""Trim decision matrix. Service: Sunday 10:30, clock cut 60 s before."""

from __future__ import annotations

from datetime import datetime

import pytest

from service_upload.config import Schedule
from service_upload.decision import Action, plan_recording, resolve_trim
from service_upload.detect import Detection

SCHED = Schedule()  # Sunday 10:30, pre_cut 60 s, max_early 120 min
# 2026-05-03 is a Sunday; 2026-05-04 a Monday.


def test_sunday_before_the_cut_trims():
    plan = plan_recording("2026-05-03 10-15-02.mp4", SCHED)
    assert plan.action is Action.PROCESS and plan.trim
    assert plan.recorded_at == datetime(2026, 5, 3, 10, 15, 2)
    # Cut at 10:29:00, which is 13:58 into the recording.
    assert plan.clock_cut == 13 * 60 + 58
    assert plan.nominal_offset == 14 * 60 + 58
    assert plan.search_start == 0.0  # clamped: window opens 30 min before 10:30
    assert plan.search_end == plan.nominal_offset + 20 * 60


def test_clock_cut_is_before_the_nominal_start():
    plan = plan_recording("2026-05-03 10-00-00.mp4", SCHED)
    assert plan.nominal_offset - plan.clock_cut == 60


def test_sunday_inside_lead_in_does_not_trim():
    plan = plan_recording("2026-05-03 10-29-30.mp4", SCHED)
    assert plan.action is Action.PROCESS and not plan.trim


def test_sunday_exactly_at_cut_does_not_trim():
    plan = plan_recording("2026-05-03 10-29-00.mp4", SCHED)
    assert plan.action is Action.PROCESS and not plan.trim


def test_sunday_after_service_began_does_not_trim():
    plan = plan_recording("2026-05-03 10-41-10.mp4", SCHED)
    assert plan.action is Action.PROCESS and not plan.trim
    assert "after the service began" in plan.reason


def test_absurdly_early_is_held():
    plan = plan_recording("2026-05-03 06-00-00.mp4", SCHED)
    assert plan.action is Action.HOLD
    assert resolve_trim(plan, None, SCHED).action is Action.HOLD


def test_early_but_within_limit_trims():
    plan = plan_recording("2026-05-03 08-31-00.mp4", SCHED)  # 119 min early
    assert plan.action is Action.PROCESS and plan.trim


def test_non_sunday_processes_without_trim():
    plan = plan_recording("2026-05-04 10-15-02.mp4", SCHED)
    assert plan.action is Action.PROCESS and not plan.trim
    d = resolve_trim(plan, None, SCHED)
    assert d.action is Action.PROCESS and d.trim_seconds == 0 and d.source == "none"


@pytest.mark.parametrize(
    "name",
    [
        "stream.mp4",
        "2026-05-03 10-15-02.mkv",
        "2026-05-03_10-15-02.mp4",
        "2026-05-03 10-15-02.mp4.part",
        "2026-13-03 10-15-02.mp4",  # month 13
        "2026-02-30 10-15-02.mp4",  # no such day
        "x2026-05-03 10-15-02.mp4",
    ],
)
def test_non_matching_filename_is_ignored(name):
    assert plan_recording(name, SCHED) is None


# --- Audio vs clock ---------------------------------------------------------

PLAN = plan_recording("2026-05-03 10-15-02.mp4", SCHED)  # nominal at 898 s


def test_confident_detection_wins_over_clock():
    det = Detection(1100.0, "pre-roll end detected", contrast=0.3)  # service started ~3.4 min late
    d = resolve_trim(PLAN, det, SCHED)
    assert d.action is Action.PROCESS
    assert d.source == "audio"
    assert d.trim_seconds == 1100.0 - SCHED.audio_pad_seconds


def test_refused_detection_falls_back_to_clock():
    d = resolve_trim(PLAN, Detection(None, "no strong match"), SCHED)
    assert d.action is Action.PROCESS
    assert d.source == "clock"
    assert d.trim_seconds == PLAN.clock_cut


def test_missing_detection_falls_back_to_clock():
    d = resolve_trim(PLAN, None, SCHED)
    assert d.source == "clock" and d.trim_seconds == PLAN.clock_cut


@pytest.mark.parametrize("minutes_late", [16, 45])
def test_wild_disagreement_is_held(minutes_late):
    det = Detection(PLAN.nominal_offset + minutes_late * 60, "pre-roll end detected", contrast=0.3)
    d = resolve_trim(PLAN, det, SCHED)
    assert d.action is Action.HOLD
    assert d.trim_seconds == 0


def test_disagreement_just_inside_tolerance_uses_audio():
    det = Detection(PLAN.nominal_offset + 14.5 * 60, "pre-roll end detected", contrast=0.3)
    assert resolve_trim(PLAN, det, SCHED).source == "audio"
