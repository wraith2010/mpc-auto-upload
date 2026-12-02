"""Decision logic: what to do with a recording, and where to cut it.

Two steps, both pure functions:

* :func:`plan_recording` works from the filename alone. It says whether the
  file is ours at all, whether it should be held, and whether a trim applies
  (and if so, the clock-based estimate and the window to search for audio).
* :func:`resolve_trim` combines that plan with an audio detection result.
  Audio is primary; the clock is only the fallback when detection refuses.
  A confident detection that disagrees wildly with the clock is held for a
  human, never overridden by the clock.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum

from .config import Schedule
from .detect import Detection

# OBS default naming: "2026-05-03 10-15-02.mp4" (date, then start time).
FILENAME_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2})-(\d{2})-(\d{2})\.mp4$")


class Action(str, Enum):
    PROCESS = "process"
    HOLD = "hold"


@dataclass(frozen=True)
class Plan:
    action: Action
    recorded_at: datetime
    trim: bool
    reason: str
    # Seconds into the recording, only meaningful when ``trim`` is True:
    clock_cut: float | None = None  # where the clock says to cut
    nominal_offset: float | None = None  # where the service nominally starts
    search_start: float | None = None
    search_end: float | None = None


@dataclass(frozen=True)
class TrimDecision:
    action: Action
    trim_seconds: float  # 0 means no trim
    source: str  # "audio" | "clock" | "none"
    reason: str


def parse_recording_time(filename: str) -> datetime | None:
    m = FILENAME_RE.match(filename)
    if not m:
        return None
    try:
        return datetime(*(int(g) for g in m.groups()))
    except ValueError:  # e.g. month 13
        return None


def plan_recording(filename: str, schedule: Schedule) -> Plan | None:
    """Plan for ``filename``; None means "not a recording, ignore entirely"."""
    start = parse_recording_time(filename)
    if start is None:
        return None

    if start.weekday() != schedule.service_weekday:
        return Plan(Action.PROCESS, start, trim=False, reason="not a service day: no trim")

    nominal = datetime.combine(start.date(), schedule.service_time)
    cut = nominal - timedelta(seconds=schedule.pre_cut_seconds)

    if start >= nominal:
        return Plan(Action.PROCESS, start, trim=False, reason="started after the service began: no trim")
    if start >= cut:
        return Plan(Action.PROCESS, start, trim=False, reason="started inside the lead-in: no trim")
    if nominal - start > timedelta(minutes=schedule.max_early_minutes):
        return Plan(
            Action.HOLD,
            start,
            trim=False,
            reason=f"started {(nominal - start)} before the service; held for review",
        )

    nominal_offset = (nominal - start).total_seconds()
    return Plan(
        Action.PROCESS,
        start,
        trim=True,
        reason="trim before service",
        clock_cut=(cut - start).total_seconds(),
        nominal_offset=nominal_offset,
        search_start=max(0.0, nominal_offset - schedule.search_before_minutes * 60),
        search_end=nominal_offset + schedule.search_after_minutes * 60,
    )


def resolve_trim(plan: Plan, detection: Detection | None, schedule: Schedule) -> TrimDecision:
    """Final cut point from a trim plan and an (optional) audio detection."""
    if plan.action is Action.HOLD:
        return TrimDecision(Action.HOLD, 0.0, "none", plan.reason)
    if not plan.trim:
        return TrimDecision(Action.PROCESS, 0.0, "none", plan.reason)

    if detection is not None and detection.found:
        drift = detection.end_seconds - plan.nominal_offset
        if abs(drift) > schedule.max_disagreement_minutes * 60:
            return TrimDecision(
                Action.HOLD,
                0.0,
                "none",
                f"audio found pre-roll end at {detection.end_seconds:.1f}s, "
                f"{drift / 60:+.1f} min from the nominal start; held for review",
            )
        cut = max(0.0, detection.end_seconds - schedule.audio_pad_seconds)
        return TrimDecision(Action.PROCESS, cut, "audio", f"pre-roll ends at {detection.end_seconds:.1f}s")

    why = detection.reason if detection is not None else "detection unavailable"
    return TrimDecision(Action.PROCESS, plan.clock_cut, "clock", f"clock fallback ({why})")
