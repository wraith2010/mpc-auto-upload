"""How many recordings may be uploaded per day.

The count comes from the state file (``uploaded_at`` since local midnight), so
it survives restarts and needs no resetting. The dashboard can override the
configured limit for the rest of the day; the override names the day it's for,
so it lapses at midnight too.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from .config import Config
from .shorts_store import published_times
from .state import StateStore

YOUTUBE_MAX = 100  # YouTube's own default cap on API uploads per project per day


def _now(now: float | None) -> datetime:
    return datetime.fromtimestamp(time.time() if now is None else now)


def _override_file(cfg: Config) -> Path:
    return cfg.paths.state_file.with_name("upload_limit.json")


def override(cfg: Config, now: float | None = None) -> int | None:
    """Today's override, if there is one."""
    try:
        data = json.loads(_override_file(cfg).read_text(encoding="utf-8"))
        if data["date"] == _now(now).date().isoformat():
            return int(data["limit"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def limit_today(cfg: Config, now: float | None = None) -> int:
    o = override(cfg, now)
    return cfg.youtube.daily_limit if o is None else o


def set_override(cfg: Config, limit: int | None, now: float | None = None) -> None:
    """Change the limit until midnight; None goes back to the configured one."""
    path = _override_file(cfg)
    if limit is None:
        path.unlink(missing_ok=True)
        return
    if not 0 <= limit <= YOUTUBE_MAX:
        raise ValueError(f"the limit must be from 0 to {YOUTUBE_MAX} (YouTube's own daily maximum)")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"date": _now(now).date().isoformat(), "limit": limit}), encoding="utf-8")
    tmp.replace(path)


def uploads_today(store: StateStore, now: float | None = None, shorts: list[float] | None = None) -> int:
    midnight = _now(now).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    # Videos since replaced by a re-upload used up the quota too.
    uploads = (v for _, rec in store.items() for v in (rec, *(rec.get("replaced") or [])))
    times = [v.get("uploaded_at") or 0 for v in uploads] + list(shorts or [])
    return sum(1 for t in times if t >= midnight)


def uploads_left(cfg: Config, store: StateStore, now: float | None = None) -> int:
    return max(0, limit_today(cfg, now) - uploads_today(store, now, published_times(cfg)))
