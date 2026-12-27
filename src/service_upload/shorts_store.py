"""Shorts: what exists, what's queued, and the dashboard settings for them.

Kept apart from ``state.json`` so nothing about shorts can change how a full
recording is handled. The dashboard, the job that makes drafts and the job
that publishes all write here, so every change goes through :func:`edit`,
which holds a file lock around read, change and atomic rewrite.

A short moves through::

    making ──► draft ──► approved ──► publishing ──► published
                 ▲  │
                 │  └──► render (edited, waiting to be rendered again)
                 └───────────┘        failed (couldn't be rendered)

Only :func:`service_upload.shorts.approve` makes a short ``approved``, and
only an approved one is ever uploaded.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .config import Config

_thread_lock = threading.Lock()  # covers platforms without fcntl, and threads in one process


class Busy(RuntimeError):
    pass


def shorts_dir(cfg: Config) -> Path:
    return cfg.paths.shorts_dir or cfg.paths.intro_clip.parent.parent / "shorts"


def media_dir(cfg: Config) -> Path:
    return cfg.paths.media_dir or cfg.paths.intro_clip.parent.parent / "media"


def _state_path(cfg: Config, name: str) -> Path:
    return cfg.paths.state_file.with_name(name)


@contextlib.contextmanager
def file_lock(path: Path, wait: bool = True) -> Iterator[None]:
    """An exclusive lock on ``path``. With ``wait=False``, raise :class:`Busy` if it's taken."""
    try:
        import fcntl
    except ImportError:  # not on POSIX (developer machine)
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError as exc:
            raise Busy(f"{path.stem} is already running") from exc
        yield


def job_lock(cfg: Config, job: str):
    """Held for as long as a job ("make" or "publish") runs. Auto-deploy waits for these too."""
    return file_lock(_state_path(cfg, f"shorts-{job}.lock"), wait=False)


def _write_json(path: Path, data: dict, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def load(cfg: Config) -> dict:
    """{"since": when shorts were switched on, "jobs": {recording: ...}, "shorts": {id: ...}}."""
    try:
        data = json.loads(_state_path(cfg, "shorts.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    data.setdefault("since", None)
    data.setdefault("jobs", {})
    data.setdefault("shorts", {})
    return data


@contextlib.contextmanager
def edit(cfg: Config) -> Iterator[dict]:
    """Change the shorts state. Nothing is written if the block raises."""
    with _thread_lock, file_lock(_state_path(cfg, "shorts.json.lock")):
        data = load(cfg)
        # Recordings uploaded from now on get shorts on their own; older ones by button.
        data["since"] = data["since"] or time.time()
        yield data
        _write_json(_state_path(cfg, "shorts.json"), data)


@dataclass(frozen=True)
class Settings:
    api_key: str = ""  # Anthropic, for choosing clips; blank falls back to ANTHROPIC_API_KEY
    auto: bool = True  # make drafts for every newly uploaded service
    per_service: int = 3
    card_title: str = "Marple Presbyterian Church"
    card_lines: str = "Join us Sundays at 10:30 AM\nwww.marplepres.org"
    card_media: str = ""  # a file in the media folder to use as the ending card instead
    logo: str = ""  # an image in the media folder, shown in a corner of each clip
    links: str = "Visit us online: https://www.marplepres.org/"  # added to each suggested description

    @property
    def key(self) -> str:
        return self.api_key or os.environ.get("ANTHROPIC_API_KEY", "")


def load_settings(cfg: Config) -> Settings:
    try:
        data = json.loads(_state_path(cfg, "shorts_settings.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Settings()
    known = {f.name for f in fields(Settings)}
    return Settings(**{k: v for k, v in data.items() if k in known})


def save_settings(cfg: Config, settings: Settings) -> None:
    # 0600: it holds the API key.
    _write_json(_state_path(cfg, "shorts_settings.json"), asdict(settings), 0o600)


def published_times(cfg: Config) -> list[float]:
    """When each short was uploaded: they count toward the daily upload limit."""
    try:
        shorts = load(cfg)["shorts"].values()
    except (OSError, ValueError):
        return []
    return [s["uploaded_at"] for s in shorts if s.get("uploaded_at")]
