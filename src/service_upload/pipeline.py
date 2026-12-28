"""Orchestration: one pass over the watch folder.

For each recording, ``run_once`` advances it as far as it can go through the
stages in :mod:`service_upload.state`, saving after every stage so a crash at
any point re-enters at the right place:

* still being written -> wait (size must be unchanged since the last run and
  the file must be at least ``watch.min_age_minutes`` old);
* ready -> plan, detect, decide trim, render;
* rendered -> upload (no re-render);
* uploaded -> email the link (if set up), delete the render; the original stays put.

External effects (detection, ffmpeg, ffprobe, YouTube, the clock) are injected
through :class:`Deps` so tests can stub them.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

from . import detect as detect_mod
from . import notify
from . import render as render_mod
from .config import Config
from .decision import Action, Plan, TrimDecision, plan_recording, resolve_trim
from .detect import Detection, DetectionError
from .history import History, HistoryLogHandler
from .limits import uploads_left
from .render import RenderJob
from .state import Stage, StateStore
from .upload import Uploader, UploadOffline, UploadUnclear, YouTubeUploader, make_description, make_title

log = logging.getLogger(__name__)

LIMIT_REACHED = "today's upload limit is used up"
# Catching up can take all day; systemd kills a run at 6 hours (TimeoutStartSec). Past this,
# leave the rest for the next run rather than start a render that might be cut off.
RUN_BUDGET_SECONDS = 3 * 3600
# While YouTube can't be reached, every run tries again for this long before a person is asked.
OFFLINE_SECONDS = 24 * 3600
CHECK_YOUTUBE = "Look in YouTube Studio, then say here whether it's there"


def _default_uploader(cfg: Config) -> Uploader:
    return YouTubeUploader.from_files(cfg.youtube.client_secrets, cfg.youtube.token)


@dataclass
class Deps:
    detect: Callable[..., Detection] = detect_mod.find_preroll_end
    render: Callable[[RenderJob], None] = render_mod.render
    probe_duration: Callable[[Path, str], float] = render_mod.probe_duration
    uploader_factory: Callable[[Config], Uploader] = _default_uploader
    clock: Callable[[], float] = time.time
    send_email: Callable[[notify.EmailSettings, EmailMessage], None] = notify.send


@dataclass(frozen=True)
class Outcome:
    name: str
    status: str
    message: str = ""
    error: bool = False


@dataclass
class _Run:
    cfg: Config
    deps: Deps
    store: StateStore
    history: History | None = None
    stats: Counter = field(default_factory=Counter)
    last_detection: Detection | None = field(default=None, init=False)
    _uploader: Uploader | None = field(default=None, init=False)

    @property
    def uploader(self) -> Uploader:
        if self._uploader is None:
            self._uploader = self.deps.uploader_factory(self.cfg)
        return self._uploader

    def event(self, name: str, outcome: str, detail: str = "", data: dict | None = None) -> None:
        """Count it for the run summary and record it for the dashboard."""
        self.stats[outcome] += 1
        if self.history is None:
            return
        try:
            self.history.event(name, outcome, detail, data)
        except Exception as exc:  # the dashboard's record must never break a run
            log.warning("could not record history event for %s: %s", name, exc)


def fmt_seconds(seconds: float | None) -> str:
    """838 -> '13:58', 3725 -> '1:02:05'."""
    if seconds is None:
        return "–"
    s = round(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def preroll_reference(cfg: Config) -> Path | None:
    """The pre-roll file if there is one; None means learn the loop from each recording."""
    ref = cfg.paths.preroll_reference
    return ref if ref is not None and ref.is_file() else None


def detection_record(det: Detection | None) -> dict | None:
    if det is None:
        return None
    return {
        "found": det.found,
        "end_seconds": det.end_seconds,
        "reason": det.reason,
        "contrast": round(det.contrast, 3),
        "run_seconds": round(det.run_seconds, 1),
        "loop_seconds": round(det.loop_seconds, 1),
    }


@contextlib.contextmanager
def _run_lock(state_file: Path):
    """Exclusive lock so a manual run can't overlap the timer's run."""
    try:
        import fcntl
    except ImportError:  # not on POSIX (e.g. developer machine)
        fcntl = None
    if fcntl is None:
        yield
        return
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with open(state_file.with_name(state_file.name + ".lock"), "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("another service-upload run is in progress") from exc
        yield


def _is_stable(path: Path, rec: dict | None, now: float, min_age_s: float) -> bool:
    st = path.stat()
    if rec is None or st.st_size == 0 or rec.get("size") != st.st_size:
        return False
    return now - st.st_mtime >= min_age_s


def _decide(run: _Run, path: Path, plan: Plan, rec: dict) -> TrimDecision:
    cfg, sched = run.cfg, run.cfg.schedule
    release = rec.get("release")
    if release is not None:
        return TrimDecision(Action.PROCESS, float(release.get("trim_seconds") or 0.0), "manual", "released by operator")
    if plan.action is Action.HOLD or not plan.trim:
        return resolve_trim(plan, None, sched)

    duration = run.deps.probe_duration(path, cfg.tools.ffprobe)
    try:
        det = run.deps.detect(
            path,
            preroll_reference(cfg),
            search_start=plan.search_start,
            search_end=min(plan.search_end, duration),
            ffmpeg=cfg.tools.ffmpeg,
            # Before where the clock would cut, it's pre-roll: learn the loop there.
            learn_end=plan.clock_cut,
        )
    except DetectionError as exc:
        log.warning("%s: detection error: %s", path.name, exc)
        det = Detection(None, f"detection error: {exc}")
    run.last_detection = det
    decision = resolve_trim(plan, det, sched)
    if decision.source == "clock":
        log.warning("%s: %s", path.name, decision.reason)
    if decision.action is Action.PROCESS and decision.trim_seconds >= duration:
        return TrimDecision(
            Action.HOLD,
            0.0,
            "none",
            f"cut point {decision.trim_seconds:.0f}s is past the end of the recording ({duration:.0f}s)",
        )
    return decision


def _email(run: _Run, name: str, rec: dict) -> None:
    """Email the new video's link, once per video. Failing to send never stops the recording finishing."""
    video_id = rec.get("video_id")
    if not video_id or rec.get("emailed_video") == video_id:
        return
    settings = notify.load(run.cfg)
    if not settings.enabled:
        return
    plan = plan_recording(name, run.cfg.schedule)
    try:
        msg = notify.upload_email(settings, rec, plan.recorded_at if plan else None)
        run.deps.send_email(settings, msg)
    except Exception as exc:
        log.warning("%s: the email with the link wasn't sent: %s", name, exc)
        run.store.update(name, email_error=str(exc)[-500:])
        run.event(name, "email failed", f"{exc}"[-500:] + "; send it again from the recording's page")
        return
    to = list(settings.recipients)
    run.store.update(name, emailed_video=video_id, emailed_at=time.time(), emailed_to=to, email_error=None)
    log.info("%s: link emailed to %s", name, ", ".join(to))
    run.event(name, "emailed", f"link sent to {', '.join(to)}", {"video_id": video_id, "to": to})


def _finish(run: _Run, name: str, rec: dict) -> None:
    """Email the link, then delete the render; the original stays where OBS put it."""
    _email(run, name, rec)
    if rec.get("render"):
        Path(rec["render"]).unlink(missing_ok=True)
    run.store.update(name, stage=Stage.DONE, done_at=time.time())
    run.event(name, "done", "render cleaned up; original left in place", {"video_id": rec.get("video_id")})


def _advance(run: _Run, path: Path, plan: Plan) -> Outcome:
    cfg, store, name = run.cfg, run.store, path.name
    rec = store.get(name) or {}
    stage = Stage(rec["stage"]) if rec.get("stage") else None

    if stage in (Stage.DONE, Stage.HELD, Stage.SKIPPED):
        return Outcome(name, stage.value)

    if stage is None:
        age_days = (run.deps.clock() - plan.recorded_at.timestamp()) / 86400
        if age_days > cfg.watch.max_age_days:
            reason = f"already {age_days:.0f} days old when first seen; release it to process it"
            st = path.stat()
            store.update(name, stage=Stage.SKIPPED, reason=reason, size=st.st_size, mtime=st.st_mtime)
            run.event(name, "skipped", reason)
            return Outcome(name, "skipped", reason)

    if stage in (None, Stage.SEEN):
        if rec.get("upload_session"):  # a new render can't be sent to an upload begun with another file
            raise UploadUnclear("an earlier upload was interrupted and its render is gone")
        now = run.deps.clock()
        if not _is_stable(path, rec or None, now, cfg.watch.min_age_minutes * 60):
            st = path.stat()
            if not rec:
                run.event(name, "new", "found in the watch folder", {"size": st.st_size})
            store.update(name, stage=Stage.SEEN, size=st.st_size, mtime=st.st_mtime)
            return Outcome(name, "waiting", "not yet stable")
        # Checked before rendering, so renders that can't be uploaded don't pile up.
        if not uploads_left(cfg, store):
            return Outcome(name, "waiting", LIMIT_REACHED)

        run.last_detection = None
        decision = _decide(run, path, plan, rec)
        det = detection_record(run.last_detection)
        if decision.action is Action.HOLD:
            store.update(name, stage=Stage.HELD, reason=decision.reason, held_at=time.time(), detection=det)
            log.warning("%s: held: %s", name, decision.reason)
            run.event(name, "held", decision.reason, {"detection": det})
            return Outcome(name, "held", decision.reason)

        output = cfg.paths.work_dir / f"{path.stem}.rendered.mp4"
        log.info("%s: rendering (trim %.1fs, %s)", name, decision.trim_seconds, decision.source)
        render_started = time.time()
        run.deps.render(
            RenderJob(
                source=path,
                intro=cfg.paths.intro_clip,
                output=output,
                trim_seconds=decision.trim_seconds,
                settings=cfg.render,
                ffmpeg=cfg.tools.ffmpeg,
                ffprobe=cfg.tools.ffprobe,
            )
        )
        rec = store.update(
            name,
            stage=Stage.RENDERED,
            render=str(output),
            trim_seconds=decision.trim_seconds,
            trim_source=decision.source,
            trim_reason=decision.reason,
            detection=det,
            rendered_at=time.time(),
            render_seconds=round(time.time() - render_started, 1),
            attempts=0,  # attempts counts consecutive failures
            last_error=None,
        )
        run.event(
            name,
            "rendered",
            f"trimmed {fmt_seconds(decision.trim_seconds)} ({decision.source}): {decision.reason}",
            {
                "trim_seconds": decision.trim_seconds,
                "trim_source": decision.source,
                "detection": det,
                "render_seconds": rec["render_seconds"],
            },
        )
        stage = Stage.RENDERED

    if stage is Stage.RENDERED:
        render_path = Path(rec["render"])
        if not render_path.exists():
            if rec.get("upload_session"):
                raise UploadUnclear("the upload was interrupted and its render is gone, so it can't be carried on")
            store.update(name, stage=Stage.SEEN, last_error="rendered file missing; will re-render")
            return Outcome(name, "waiting", "render missing; will re-render next run")
        if not uploads_left(cfg, store):
            return Outcome(name, "waiting", LIMIT_REACHED)
        title = make_title(cfg.youtube.title_template, plan.recorded_at, cfg.schedule.service_weekday)
        log.info("%s: uploading as %r (public)", name, title)
        video_id = run.uploader.upload(
            render_path,
            title=title,
            description=make_description(cfg.youtube.description, plan.recorded_at, cfg.schedule),
            tags=cfg.youtube.tags,
            category_id=cfg.youtube.category_id,
            # Saved as soon as there is one: whatever happens next, the next try starts by asking
            # YouTube about this upload instead of publishing the service a second time.
            session=rec.get("upload_session"),
            on_session=lambda uri: store.update(name, upload_session=uri),
        )
        rec = store.update(
            name,
            stage=Stage.UPLOADED,
            video_id=video_id,
            title=title,
            uploaded_at=time.time(),
            attempts=0,
            last_error=None,
            upload_session=None,
            offline_since=None,
        )
        run.event(name, "uploaded", title, {"video_id": video_id, "title": title})
        stage = Stage.UPLOADED

    if stage is Stage.UPLOADED:
        _finish(run, name, rec)
        log.info("%s: done (video %s)", name, rec.get("video_id"))
        return Outcome(name, "done", rec.get("video_id", ""))

    return Outcome(name, stage.value if stage else "unknown")


def _hold_unclear(run: _Run, name: str, exc: Exception) -> Outcome:
    reason = f"It may already be on YouTube: {exc}. {CHECK_YOUTUBE}."
    run.store.update(
        name, stage=Stage.HELD, reason=reason, held_at=time.time(), unclear=True, last_error=None, offline_since=None
    )
    log.error("%s: held: %s", name, reason)
    run.event(name, "held", reason)
    return Outcome(name, "held", reason, error=True)


def _record_offline(run: _Run, name: str, exc: Exception) -> Outcome:
    """YouTube can't be reached. That says nothing about the recording, so it isn't counted as a failed attempt."""
    rec, now = run.store.get(name) or {}, run.deps.clock()
    since = rec.get("offline_since") or now
    fields = {"offline_since": since, "last_error": str(exc)[-1000:]}
    held = now - since >= OFFLINE_SECONDS
    if held:
        fields.update(stage=Stage.HELD, held_at=time.time(), reason=f"couldn't reach YouTube for a day: {exc}")
    run.store.update(name, **fields)
    log.warning("%s: couldn't reach YouTube, will try again: %s", name, exc)
    # Said once at the start and once on giving up, not on every run in between.
    news = held or not rec.get("offline_since")
    if news:
        run.event(name, "error", str(exc)[-1000:], {"offline": True, "held": held})
    return Outcome(name, "error" if news else "waiting", str(exc), error=news)


def _record_failure(run: _Run, name: str, exc: Exception) -> Outcome:
    if isinstance(exc, UploadUnclear):
        return _hold_unclear(run, name, exc)
    if isinstance(exc, UploadOffline):
        return _record_offline(run, name, exc)
    rec = run.store.get(name) or {}
    attempts = int(rec.get("attempts", 0)) + 1
    fields = {"attempts": attempts, "last_error": str(exc)[-1000:]}
    # Never hold something already on YouTube; it only needs cleanup.
    if attempts >= run.cfg.watch.max_attempts and rec.get("stage") != Stage.UPLOADED.value:
        fields.update(stage=Stage.HELD, held_at=time.time(), reason=f"failed {attempts} times: {exc}")
    run.store.update(name, **fields)
    log.error("%s: %s", name, exc)
    run.event(name, "error", str(exc)[-1000:], {"attempts": attempts, "held": "stage" in fields})
    return Outcome(name, "error", str(exc), error=True)


def run_once(cfg: Config, deps: Deps | None = None, history: History | None = None) -> list[Outcome]:
    """One pass. With ``history``, the run, its events and its log go to the dashboard's record."""
    deps = deps or Deps()
    outcomes: list[Outcome] = []
    with _run_lock(cfg.paths.state_file):
        run = _Run(cfg, deps, StateStore(cfg.paths.state_file), history)
        handler = None
        if history is not None:
            history.begin_run(cfg.dashboard.history_days)
            handler = HistoryLogHandler(history)
            logging.getLogger("service_upload").addHandler(handler)
        fatal: list[str] = []
        try:
            only = _take_request(cfg)
            if only is not None:
                _run_requested(run, only, outcomes)
            else:
                _scan(run, outcomes)
        except Exception as exc:
            fatal.append(f"run failed: {exc}")
            raise
        finally:
            if history is not None:
                logging.getLogger("service_upload").removeHandler(handler)
                errors = [f"{o.name}: {o.message}" for o in outcomes if o.error] + fatal
                history.end_run(dict(run.stats), errors)
    return outcomes


def _scan(run: _Run, outcomes: list[Outcome]) -> None:
    cfg = run.cfg
    if not cfg.paths.watch_dir.is_dir():
        raise FileNotFoundError(f"watch dir does not exist: {cfg.paths.watch_dir}")

    started = time.monotonic()
    # Names start with the date, so this is oldest first.
    for path in sorted(p for p in cfg.paths.watch_dir.iterdir() if p.is_file()):
        if time.monotonic() - started > RUN_BUDGET_SECONDS:
            log.info("this run has been going a while; the rest wait for the next one")
            break
        plan = plan_recording(path.name, cfg.schedule)
        if plan is None:
            continue  # not a recording: ignored entirely, not even recorded
        try:
            outcomes.append(_advance(run, path, plan))
        except Exception as exc:
            outcomes.append(_record_failure(run, path.name, exc))

    # Uploaded, but the original has since gone from the watch folder: just clean up.
    for name, rec in run.store.items():
        if rec.get("stage") == Stage.UPLOADED.value and not (cfg.paths.watch_dir / name).exists():
            _finish(run, name, rec)
            outcomes.append(Outcome(name, "done", rec.get("video_id", "")))


def _run_requested(run: _Run, name: str, outcomes: list[Outcome]) -> None:
    """Process just ``name``, whatever its age, and leave every other recording alone."""
    path, plan = run.cfg.paths.watch_dir / name, plan_recording(name, run.cfg.schedule)
    if plan is None or not path.is_file():
        raise FileNotFoundError(f"requested recording is not in the watch folder: {name}")
    log.info("%s: processing only this recording, as requested", name)
    try:
        rec = run.store.get(name) or {}
        stage = rec.get("stage")
        if rec.get("unclear"):
            outcomes.append(Outcome(name, "held", rec.get("reason") or ""))
            return
        resume = resumable(rec)
        if resume:  # only the upload failed: the finished render is still good
            run.store.update(name, stage=Stage.RENDERED, attempts=0, reason=None, last_error=None, offline_since=None)
        elif stage not in (Stage.DONE.value, Stage.UPLOADED.value):
            # Counts as a first look, so it isn't skipped for its age or made to wait for a
            # second run. _is_stable still refuses a file that was written to recently.
            st = path.stat()
            run.store.update(
                name, stage=Stage.SEEN, size=st.st_size, mtime=st.st_mtime, attempts=0, reason=None, last_error=None
            )
        outcomes.append(_advance(run, path, plan))
    except Exception as exc:
        outcomes.append(_record_failure(run, name, exc))


def resumable(rec: dict) -> bool:
    """Whether there's a finished render to upload, so there's no need to make it again."""
    return rec.get("stage") in (Stage.RENDERED.value, Stage.HELD.value) and Path(rec.get("render") or "").is_file()


def queue_skipped(cfg: Config, only: str | None = None) -> int:
    """Put every skipped recording (or just ``only``) back in the queue. Returns how many."""
    with _run_lock(cfg.paths.state_file):
        store = StateStore(cfg.paths.state_file)
        n = 0
        for name, rec in store.items():
            if only is not None and name != only:
                continue
            path = cfg.paths.watch_dir / name
            if rec.get("stage") != Stage.SKIPPED.value or not path.is_file():
                continue
            st = path.stat()
            store.update(name, stage=Stage.SEEN, size=st.st_size, mtime=st.st_mtime, reason=None, attempts=0)
            n += 1
    log.info("%d skipped recording(s) queued", n)
    return n


REQUEST_MAX_AGE = 3600  # a request that never ran mustn't publish something by surprise later


def _request_file(cfg: Config) -> Path:
    return cfg.paths.state_file.with_name("process.json")


def request_one(cfg: Config, name: str) -> None:
    """Ask the next run to process ``name`` and nothing else."""
    if plan_recording(name, cfg.schedule) is None or Path(name).name != name:
        raise ValueError(f"{name} is not a recording")
    with _run_lock(cfg.paths.state_file):
        rec = StateStore(cfg.paths.state_file).get(name) or {}
        if rec.get("stage") in (Stage.DONE.value, Stage.UPLOADED.value):
            raise ValueError(f"{name} is already on YouTube")
        if rec.get("unclear"):
            raise ValueError(f"{name} may already be on YouTube. {CHECK_YOUTUBE}")
        path = cfg.paths.watch_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"{name} is not in the watch folder")
        if time.time() - path.stat().st_mtime < cfg.watch.min_age_minutes * 60:
            raise ValueError(
                f"{name} was written to in the last {cfg.watch.min_age_minutes:g} minutes; try again later"
            )
        _write_request(cfg, name)


def _write_request(cfg: Config, name: str) -> None:
    req = _request_file(cfg)
    tmp = req.with_name(req.name + ".tmp")
    tmp.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(json.dumps({"name": name, "at": time.time()}), encoding="utf-8")
    tmp.replace(req)


def cancel_request(cfg: Config) -> None:
    _request_file(cfg).unlink(missing_ok=True)


def _take_request(cfg: Config) -> str | None:
    """The recording asked for, once: the request is removed before acting on it."""
    req = _request_file(cfg)
    try:
        raw = req.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    req.unlink()
    try:
        data = json.loads(raw)
        name, at = str(data["name"]), float(data["at"])
    except (ValueError, KeyError, TypeError):
        log.warning("ignoring an unreadable request to process one recording")
        return None
    if time.time() - at > REQUEST_MAX_AGE:
        log.warning("%s: ignoring a request to process it that is over an hour old", name)
        return None
    return name


def release(cfg: Config, name: str, trim_seconds: float, via: str = "command line") -> dict:
    """Clear a hold (or a skip) so the next run processes ``name`` with a manual trim."""
    with _run_lock(cfg.paths.state_file):
        store = StateStore(cfg.paths.state_file)
        rec = store.get(name)
        if rec is None:
            raise KeyError(f"{name} is not in the state file")
        if rec.get("stage") not in (Stage.HELD.value, Stage.SKIPPED.value):
            raise ValueError(f"{name} is {rec.get('stage')}, not held or skipped")
        if rec.get("unclear"):
            raise ValueError(f"{name} may already be on YouTube. {CHECK_YOUTUBE}")
        if rec.get("upload_session"):
            raise ValueError(f"the upload of {name} had begun and may have finished: press Process to carry on with it")
        src = cfg.paths.watch_dir / name
        st = src.stat()
        store.update(
            name,
            stage=Stage.SEEN,
            size=st.st_size,
            mtime=st.st_mtime,
            release={"trim_seconds": trim_seconds},
            render=None,  # any earlier render has the wrong trim
            attempts=0,
            reason=None,
            last_error=None,
            offline_since=None,
        )
        _record_by_hand(cfg, name, "released", f"released from the {via}", trim_seconds, via)
        return store.get(name)


def reupload(cfg: Config, name: str, trim_seconds: float, via: str = "dashboard") -> None:
    """Render an uploaded recording again with a new trim, and upload it as a new video.

    YouTube can't replace a video's file, and the upload-only permission can't delete one, so the
    old video stays up until someone removes it. It's kept in ``replaced`` as a reminder.
    """
    with _run_lock(cfg.paths.state_file):
        store = StateStore(cfg.paths.state_file)
        rec = store.get(name)
        if rec is None or rec.get("stage") != Stage.DONE.value:
            raise ValueError(f"{name} hasn't finished uploading, so there's nothing to replace")
        path = cfg.paths.watch_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"{name} is not in the watch folder any more")
        # fmt_seconds rounds, so the time shown on the page can be half a second off.
        if abs(trim_seconds - float(rec.get("trim_seconds") or 0.0)) <= 0.5:
            raise ValueError(f"{name} is already cut at {fmt_seconds(trim_seconds)}: change the time first")
        # Past the end, ffmpeg would happily make (and we'd publish) a video of just the intro.
        duration = render_mod.probe_duration(path, cfg.tools.ffprobe)
        if trim_seconds >= duration:
            raise ValueError(f"{fmt_seconds(trim_seconds)} is past the end of the recording ({fmt_seconds(duration)})")
        st = path.stat()
        if time.time() - st.st_mtime < cfg.watch.min_age_minutes * 60:
            raise ValueError(
                f"{name} was written to in the last {cfg.watch.min_age_minutes:g} minutes; try again later"
            )
        replaced = list(rec.get("replaced") or [])
        if rec.get("video_id"):
            replaced.append({k: rec.get(k) for k in ("video_id", "title", "uploaded_at", "trim_seconds")})
        store.update(
            name,
            stage=Stage.SEEN,
            size=st.st_size,
            mtime=st.st_mtime,
            release={"trim_seconds": trim_seconds},
            replaced=replaced,
            render=None,
            video_id=None,
            uploaded_at=None,
            attempts=0,
            reason=None,
            last_error=None,
        )
        _write_request(cfg, name)
        _record_by_hand(cfg, name, "reupload", f"re-upload requested from the {via}", trim_seconds, via)


def settle_upload(cfg: Config, name: str, video_id: str | None, via: str = "command line") -> None:
    """A person has looked on YouTube for an upload that may or may not have finished.

    With ``video_id`` it's there, and only needs finishing off; with None it isn't, so upload it.
    """
    with _run_lock(cfg.paths.state_file):
        store = StateStore(cfg.paths.state_file)
        rec = store.get(name) or {}
        if not rec.get("unclear"):
            raise ValueError(f"{name} isn't waiting for anyone to look on YouTube")
        clear = {"unclear": None, "upload_session": None, "attempts": 0, "reason": None, "last_error": None}
        plan = plan_recording(name, cfg.schedule)
        if video_id:
            title = make_title(cfg.youtube.title_template, plan.recorded_at, cfg.schedule.service_weekday)
            store.update(name, stage=Stage.UPLOADED, video_id=video_id, title=title, uploaded_at=time.time(), **clear)
            detail = f"found on YouTube ({video_id}), from the {via}"
        else:
            stage = Stage.RENDERED if resumable(rec) else Stage.SEEN
            store.update(name, stage=stage, **clear)
            detail = f"not on YouTube, so it will be uploaded; from the {via}"
        _record_event(cfg, name, "released", detail, {"video_id": video_id, "via": via})


VIDEO_ID_RE = re.compile(r"(?:youtu\.be/|[?&]v=|/video/|/shorts/|/live/|^)([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")


def parse_video_id(text: str) -> str:
    """The id in a YouTube or YouTube Studio link, or an id on its own."""
    m = VIDEO_ID_RE.search(text.strip())
    if not m:
        raise ValueError("paste the video's link from YouTube, such as https://youtu.be/abcdefghijk")
    return m[1]


def old_videos(rec: dict) -> list[dict]:
    """Videos a re-upload has replaced that haven't been marked as removed from YouTube."""
    return [v for v in rec.get("replaced") or [] if not v.get("removed")]


def mark_removed(cfg: Config, name: str, video_id: str) -> None:
    """Note that someone has removed a replaced video from YouTube."""
    with _run_lock(cfg.paths.state_file):
        store = StateStore(cfg.paths.state_file)
        rec = store.get(name) or {}
        if not any(v["video_id"] == video_id for v in old_videos(rec)):
            raise ValueError(f"{video_id or 'that video'} isn't an old version of {name}")
        store.update(
            name,
            replaced=[{**v, "removed": True} if v["video_id"] == video_id else v for v in rec["replaced"]],
        )


def _record_by_hand(cfg: Config, name: str, outcome: str, what: str, trim_seconds: float, via: str) -> None:
    detail = f"{what}: " + (f"trim {fmt_seconds(trim_seconds)}" if trim_seconds else "no trim")
    _record_event(cfg, name, outcome, detail, {"trim_seconds": trim_seconds, "via": via})


def _record_event(cfg: Config, name: str, outcome: str, detail: str, data: dict) -> None:
    """Something a person did outside a run, for the dashboard's history."""
    try:
        history = History.for_config(cfg)
    except Exception as exc:
        log.warning("%s: could not record %r: %s", name, detail, exc)
        return
    try:
        history.event(name, outcome, detail, data)
    finally:
        history.close()


def email_again(cfg: Config, name: str, send: Callable[..., None] | None = None) -> list[str]:
    """Send the email with ``name``'s link now (after a failure, or to check the wording). Returns who to."""
    with _run_lock(cfg.paths.state_file):
        store = StateStore(cfg.paths.state_file)
        rec = store.get(name) or {}
        if not rec.get("video_id") or rec.get("stage") not in (Stage.DONE.value, Stage.UPLOADED.value):
            raise ValueError(f"{name} isn't on YouTube yet, so there's no link to send")
        settings = notify.load(cfg)
        if not settings.enabled:
            raise ValueError("Email is turned off. Turn it on under Email on the System page.")
        plan = plan_recording(name, cfg.schedule)
        (send or notify.send)(settings, notify.upload_email(settings, rec, plan.recorded_at if plan else None))
        to = list(settings.recipients)
        store.update(name, emailed_video=rec["video_id"], emailed_at=time.time(), emailed_to=to, email_error=None)
    try:
        history = History.for_config(cfg)
    except Exception as exc:
        log.warning("%s: could not record the email: %s", name, exc)
        return to
    try:
        history.event(name, "emailed", f"link sent again from the dashboard to {', '.join(to)}", {"to": to})
    finally:
        history.close()
    return to
