"""Configuration: load and validate the YAML config file."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG_PATH = Path("/etc/service-upload/config.yaml")
CONFIG_ENV_VAR = "SERVICE_UPLOAD_CONFIG"

WEEKDAYS = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


class ConfigError(ValueError):
    pass


OPTIONAL_PATHS = ("preroll_reference", "done_dir", "media_dir", "shorts_dir")


@dataclass(frozen=True)
class Paths:
    watch_dir: Path
    work_dir: Path
    state_file: Path
    intro_clip: Path
    # A file of the pre-roll loop. Optional: without one (or if it's missing),
    # the loop is learned from the opening of each recording.
    preroll_reference: Path | None = None
    # No longer used: originals stay where OBS put them. Accepted so older configs still load.
    done_dir: Path | None = None
    # Ending cards, logos and clips for shorts, and the shorts themselves. Unset:
    # "media" and "shorts" next to the folder the intro is in.
    media_dir: Path | None = None
    shorts_dir: Path | None = None


@dataclass(frozen=True)
class YouTubeSettings:
    client_secrets: Path
    token: Path
    title_template: str = "Sunday Service – {long_date}"
    description: str = ""  # blank: the built-in one, DEFAULT_DESCRIPTION in upload.py
    category_id: str = "29"  # Nonprofits & Activism
    tags: tuple[str, ...] = ()
    daily_limit: int = 10  # uploads per day, midnight to midnight; the dashboard can override it for a day


@dataclass(frozen=True)
class Schedule:
    service_weekday: int = 6  # Sunday
    service_time: time = time(10, 30)
    # Clock-based cut lands this long BEFORE the nominal start. Deliberately
    # generous: dead air is cheap, a clipped opening means re-rendering.
    pre_cut_seconds: float = 60.0
    # Recordings starting earlier than this before the service are held.
    max_early_minutes: float = 120.0
    # Detection search window around the nominal start.
    search_before_minutes: float = 30.0
    search_after_minutes: float = 20.0
    # Detection further than this from the nominal start -> hold for review.
    max_disagreement_minutes: float = 15.0
    # Cut this much before the detected pre-roll end (detection is +/- ~1 s).
    audio_pad_seconds: float = 3.0
    # No recording this long after the service starts: email an alert. 0 turns that off.
    alert_after_minutes: float = 240.0


@dataclass(frozen=True)
class WatchSettings:
    # A file must be at least this old AND unchanged in size across two
    # consecutive runs. OBS writes straight to the final filename.
    min_age_minutes: float = 60.0
    max_attempts: int = 3
    # Recordings stay in the watch folder after upload, and the state file is
    # what says they're done. A recording already older than this when first
    # seen (the backlog on a first install, or everything after losing the
    # state file) is skipped rather than uploaded again. Release one to process it.
    max_age_days: float = 7.0


@dataclass(frozen=True)
class RenderSettings:
    # Fixed colour preset, not adaptive: consistency week to week matters more
    # than per-file accuracy.
    eq: str = "eq=contrast=1.05:brightness=0.02:saturation=1.10"
    loudnorm: str = "loudnorm=I=-16:TP=-1.5:LRA=11"
    width: int = 1920
    height: int = 1080
    fps: int = 30
    crf: int = 20
    preset: str = "medium"
    audio_bitrate: str = "192k"


@dataclass(frozen=True)
class Tools:
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"


@dataclass(frozen=True)
class DashboardSettings:
    # The web dashboard (service-upload web). Set WEB_PASSWORD in its environment
    # file to require a login.
    bind: str = "0.0.0.0"
    port: int = 8086
    history_days: int = 365  # runs with activity; quiet runs are kept a week


@dataclass(frozen=True)
class Config:
    paths: Paths
    youtube: YouTubeSettings
    schedule: Schedule = field(default_factory=Schedule)
    watch: WatchSettings = field(default_factory=WatchSettings)
    render: RenderSettings = field(default_factory=RenderSettings)
    tools: Tools = field(default_factory=Tools)
    dashboard: DashboardSettings = field(default_factory=DashboardSettings)


def default_config_path() -> Path:
    return Path(os.environ.get(CONFIG_ENV_VAR, DEFAULT_CONFIG_PATH))


def _section(raw: dict, name: str) -> dict:
    value = raw.get(name) or {}
    if not isinstance(value, dict):
        raise ConfigError(f"'{name}' must be a mapping")
    return value


def _require(section: dict, name: str, keys: tuple[str, ...]) -> None:
    missing = [k for k in keys if not section.get(k)]
    if missing:
        raise ConfigError(f"missing {name}.{', '.join(missing)}")


def _known(section: dict, name: str, cls) -> dict:
    allowed = set(cls.__dataclass_fields__)
    unknown = set(section) - allowed
    if unknown:
        raise ConfigError(f"unknown key(s) in '{name}': {', '.join(sorted(unknown))}")
    return section


def _parse_time(value: Any) -> time:
    if isinstance(value, time):
        return value
    if isinstance(value, int):  # YAML 1.1 reads 10:30 as sexagesimal 630
        return time(value // 60, value % 60)
    try:
        hh, mm = str(value).split(":")
        return time(int(hh), int(mm))
    except ValueError as exc:
        raise ConfigError(f"service_time must be HH:MM, got {value!r}") from exc


def config_from_dict(raw: dict) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    p = _known(_section(raw, "paths"), "paths", Paths)
    _require(p, "paths", tuple(k for k in Paths.__dataclass_fields__ if k not in OPTIONAL_PATHS))
    paths = Paths(**{k: Path(v) if v else None for k, v in p.items()})

    y = dict(_known(_section(raw, "youtube"), "youtube", YouTubeSettings))
    _require(y, "youtube", ("client_secrets", "token"))
    y["client_secrets"] = Path(y["client_secrets"])
    y["token"] = Path(y["token"])
    if "tags" in y:
        y["tags"] = tuple(y["tags"] or ())
    if "category_id" in y:
        y["category_id"] = str(y["category_id"])
    limit = y.get("daily_limit", 0)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 0:
        raise ConfigError("youtube.daily_limit must be a whole number, 0 or more")
    youtube = YouTubeSettings(**y)

    s = dict(_known(_section(raw, "schedule"), "schedule", Schedule))
    if "service_weekday" in s:
        day = str(s["service_weekday"]).lower()
        if day not in WEEKDAYS:
            raise ConfigError(f"unknown weekday {s['service_weekday']!r}")
        s["service_weekday"] = WEEKDAYS[day]
    if "service_time" in s:
        s["service_time"] = _parse_time(s["service_time"])
    schedule = Schedule(**s)

    return Config(
        paths=paths,
        youtube=youtube,
        schedule=schedule,
        watch=WatchSettings(**_known(_section(raw, "watch"), "watch", WatchSettings)),
        render=RenderSettings(**_known(_section(raw, "render"), "render", RenderSettings)),
        tools=Tools(**_known(_section(raw, "tools"), "tools", Tools)),
        dashboard=DashboardSettings(**_known(_section(raw, "dashboard"), "dashboard", DashboardSettings)),
    )


def load_config(path: Path | str) -> Config:
    path = Path(path)
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except yaml.YAMLError as exc:
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    return config_from_dict(raw or {})
