"""Email the admin when something needs a person.

Run every few minutes by service-upload-alerts.timer, separately from the
pipeline and without needing its mounts: the worst faults, such as the NAS
share being down, are the ones that stop a run from starting at all.

It only reads what the others record (``state.json``, ``shorts.json``, ``deploy.json``). What has
been sent is kept in ``alerts.json``, so each problem is emailed once, and again
only if it goes away and comes back.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

from . import notify
from .config import Config
from .decision import parse_recording_time
from .state import Stage, StateStore

log = logging.getLogger(__name__)

HOUR = 3600
LIST_SECONDS = 20  # a dead network share makes listing it hang


@dataclass(frozen=True)
class Problem:
    key: str  # the same for as long as it's the same problem
    text: str
    wait: float = 0  # seconds it has to last before it's worth an email


def _read(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _recording_problems(store: StateStore) -> list[Problem]:
    out = []
    for name, rec in store.items():
        stage, error = rec.get("stage"), rec.get("last_error")
        if rec.get("email_error"):
            text = f"The email with the link to {rec.get('title') or name} didn't reach everyone: {rec['email_error']}"
            out.append(Problem(f"email:{name}:{rec.get('video_id')}", text))
        if stage == Stage.HELD.value:
            out.append(Problem(f"held:{name}:{rec.get('held_at')}", f"{name} is held: {rec.get('reason')}"))
        elif stage in (Stage.DONE.value, Stage.SKIPPED.value) or not error:
            continue
        elif rec.get("offline_since"):
            out.append(Problem(f"offline:{name}", f"{name} can't be uploaded, YouTube can't be reached: {error}", HOUR))
        elif int(rec.get("attempts") or 0) >= 2:
            out.append(Problem(f"failing:{name}", f"{name} keeps failing: {error}"))
    return out


def _shorts_problems(cfg: Config) -> list[Problem]:
    data = _read(cfg.paths.state_file.with_name("shorts.json"))
    out = [
        Problem(f"shorts:{name}", f"Shorts couldn't be made from {name}: {job.get('error')}")
        for name, job in (data.get("jobs") or {}).items()
        if job.get("status") == "failed"
    ]
    for short_id, s in (data.get("shorts") or {}).items():
        # A draft has an error when its upload failed or was cut off.
        if s.get("error") and s.get("status") in ("failed", "draft"):
            out.append(Problem(f"short:{short_id}:{s['error']}", f"The short {s.get('title')!r}: {s['error']}"))
    return out


def _watch_names(folder: Path) -> list[str] | None:
    """What's in the watch folder; None if it's missing or doesn't answer."""
    found: list[list[str]] = []

    def look() -> None:
        with contextlib.suppress(OSError):
            found.append([p.name for p in folder.iterdir()])

    t = threading.Thread(target=look, daemon=True)
    t.start()
    t.join(LIST_SECONDS)
    return found[0] if found else None


def _missing_recording(cfg: Config, store: StateStore, now: float) -> list[Problem]:
    """The last service's recording, if it should be here by now and isn't."""
    s = cfg.schedule
    if not s.alert_after_minutes:
        return []
    at = datetime.fromtimestamp(now) - timedelta(minutes=s.alert_after_minutes)  # services before this are due
    day = at.date() - timedelta(days=(at.weekday() - s.service_weekday) % 7)
    service = datetime.combine(day, s.service_time)
    if not service <= at < service + timedelta(days=1):
        return []

    def is_it(name: str) -> bool:
        recorded = parse_recording_time(name)
        return recorded is not None and recorded.date() == day

    if any(is_it(name) for name, _ in store.items()):
        return []
    names = _watch_names(cfg.paths.watch_dir)
    if names is not None and any(map(is_it, names)):
        return []
    why = (
        f"The recordings folder ({cfg.paths.watch_dir}) can't be read: is the network share up?"
        if names is None
        else "Was OBS recording?"
    )
    return [Problem(f"missing:{day}", f"No recording has arrived for the service on {day:%A, %B} {day.day}. {why}")]


def _deploy_problems(cfg: Config) -> list[Problem]:
    d = _read(cfg.paths.state_file.with_name("deploy.json"))
    message = d.get("message") or "no details"
    if d.get("failed_commit"):  # stays set after the rollback, until a newer commit is installed
        text = f"An update ({d['failed_commit'][:7]}) couldn't be installed: {message}"
        return [Problem(f"deploy:{d['failed_commit']}", text)]
    if d.get("status") == "error":  # often just GitHub not answering for a moment
        return [Problem("deploy:error", f"Updates aren't being installed: {message}", HOUR)]
    return []


def problems(cfg: Config, now: float) -> list[Problem]:
    store = StateStore(cfg.paths.state_file)
    return (
        _recording_problems(store) + _missing_recording(cfg, store, now) + _shorts_problems(cfg) + _deploy_problems(cfg)
    )


def check(
    cfg: Config,
    send: Callable[[notify.EmailSettings, EmailMessage], None] | None = None,
    now: float | None = None,
) -> int:
    """Email any problems not emailed before, together. Returns how many there were."""
    settings = notify.for_admin(notify.load(cfg))
    if not settings.admin:
        return 0  # not set up; nothing is marked as sent, so turning it on reports what's wrong then
    now = time.time() if now is None else now
    path = cfg.paths.state_file.with_name("alerts.json")
    before = _read(path)
    current = problems(cfg, now)
    known = {p.key: before.get(p.key) or {"since": now, "sent": None} for p in current}
    new = [p for p in current if not known[p.key]["sent"] and now - known[p.key]["since"] >= p.wait]
    error = None
    if new:
        try:
            (send or notify.send)(settings, notify.alert_email(settings, [p.text for p in new]))
        except Exception as exc:  # tried again next time, as nothing is marked as sent
            error = exc
        else:
            for p in new:
                known[p.key]["sent"] = now
            log.info("alert sent to %s: %s", settings.admin, "; ".join(p.text for p in new))
    if known != before:
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(known, indent=2), encoding="utf-8")
        tmp.replace(path)
    if error is not None:
        raise RuntimeError(f"the alert wasn't sent: {error}") from error
    return len(new)
