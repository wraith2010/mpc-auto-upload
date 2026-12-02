"""Orchestration: one pass over the watch folder.

For each recording, ``run_once`` advances it as far as it can go through the
stages in :mod:`service_upload.state`, saving after every stage so a crash at
any point re-enters at the right place:

* still being written -> wait (size must be unchanged since the last run and
  the file must be at least ``watch.min_age_minutes`` old);
* ready -> plan, detect, decide trim, render;
* rendered -> upload (no re-render);
* uploaded -> move the original to the done dir and delete the render.

External effects (detection, ffmpeg, ffprobe, YouTube, the clock) are injected
through :class:`Deps` so tests can stub them.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import detect as detect_mod
from . import render as render_mod
from .config import Config
from .decision import Action, Plan, TrimDecision, plan_recording, resolve_trim
from .detect import Detection, DetectionError
from .render import RenderJob
from .state import Stage, StateStore
from .upload import Uploader, YouTubeUploader, make_title

log = logging.getLogger(__name__)


def _default_uploader(cfg: Config) -> Uploader:
    return YouTubeUploader.from_files(cfg.youtube.client_secrets, cfg.youtube.token)


@dataclass
class Deps:
    detect: Callable[..., Detection] = detect_mod.find_preroll_end
    render: Callable[[RenderJob], None] = render_mod.render
    probe_duration: Callable[[Path, str], float] = render_mod.probe_duration
    uploader_factory: Callable[[Config], Uploader] = _default_uploader
    clock: Callable[[], float] = time.time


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
    _uploader: Uploader | None = field(default=None, init=False)

    @property
    def uploader(self) -> Uploader:
        if self._uploader is None:
            self._uploader = self.deps.uploader_factory(self.cfg)
        return self._uploader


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
            cfg.paths.preroll_reference,
            search_start=plan.search_start,
            search_end=min(plan.search_end, duration),
            ffmpeg=cfg.tools.ffmpeg,
        )
    except DetectionError as exc:
        log.warning("%s: detection error: %s", path.name, exc)
        det = Detection(None, f"detection error: {exc}")
    decision = resolve_trim(plan, det, sched)
    if decision.source == "clock":
        log.warning("%s: %s", path.name, decision.reason)
    if decision.action is Action.PROCESS and decision.trim_seconds >= duration:
        return TrimDecision(
            Action.HOLD, 0.0, "none",
            f"cut point {decision.trim_seconds:.0f}s is past the end of the recording ({duration:.0f}s)",
        )
    return decision


def _finish(run: _Run, name: str, rec: dict) -> None:
    src = run.cfg.paths.watch_dir / name
    if src.exists():
        run.cfg.paths.done_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(run.cfg.paths.done_dir / name))
    if rec.get("render"):
        Path(rec["render"]).unlink(missing_ok=True)
    run.store.update(name, stage=Stage.DONE)


def _advance(run: _Run, path: Path, plan: Plan) -> Outcome:
    cfg, store, name = run.cfg, run.store, path.name
    rec = store.get(name) or {}
    stage = Stage(rec["stage"]) if rec.get("stage") else None

    if stage in (Stage.DONE, Stage.HELD):
        return Outcome(name, stage.value)

    if stage in (None, Stage.SEEN):
        now = run.deps.clock()
        if not _is_stable(path, rec or None, now, cfg.watch.min_age_minutes * 60):
            st = path.stat()
            store.update(name, stage=Stage.SEEN, size=st.st_size, mtime=st.st_mtime)
            return Outcome(name, "waiting", "not yet stable")

        decision = _decide(run, path, plan, rec)
        if decision.action is Action.HOLD:
            store.update(name, stage=Stage.HELD, reason=decision.reason)
            log.warning("%s: held: %s", name, decision.reason)
            return Outcome(name, "held", decision.reason)

        output = cfg.paths.work_dir / f"{path.stem}.rendered.mp4"
        log.info("%s: rendering (trim %.1fs, %s)", name, decision.trim_seconds, decision.source)
        run.deps.render(
            RenderJob(
                source=path,
                intro=cfg.paths.intro_clip,
                output=output,
                trim_seconds=decision.trim_seconds,
                settings=cfg.render,
                ffmpeg=cfg.tools.ffmpeg,
            )
        )
        rec = store.update(
            name,
            stage=Stage.RENDERED,
            render=str(output),
            trim_seconds=decision.trim_seconds,
            trim_source=decision.source,
            trim_reason=decision.reason,
        )
        stage = Stage.RENDERED

    if stage is Stage.RENDERED:
        render_path = Path(rec["render"])
        if not render_path.exists():
            store.update(name, stage=Stage.SEEN, last_error="rendered file missing; will re-render")
            return Outcome(name, "waiting", "render missing; will re-render next run")
        title = make_title(cfg.youtube.title_template, plan.recorded_at)
        log.info("%s: uploading as %r (unlisted)", name, title)
        video_id = run.uploader.upload(
            render_path,
            title=title,
            description=cfg.youtube.description,
            tags=cfg.youtube.tags,
            category_id=cfg.youtube.category_id,
        )
        rec = store.update(name, stage=Stage.UPLOADED, video_id=video_id, title=title)
        stage = Stage.UPLOADED

    if stage is Stage.UPLOADED:
        _finish(run, name, rec)
        log.info("%s: done (video %s)", name, rec.get("video_id"))
        return Outcome(name, "done", rec.get("video_id", ""))

    return Outcome(name, stage.value if stage else "unknown")


def _record_failure(run: _Run, name: str, exc: Exception) -> Outcome:
    rec = run.store.get(name) or {}
    attempts = int(rec.get("attempts", 0)) + 1
    fields = {"attempts": attempts, "last_error": str(exc)[-1000:]}
    # Never hold something already on YouTube; it only needs cleanup.
    if attempts >= run.cfg.watch.max_attempts and rec.get("stage") != Stage.UPLOADED.value:
        fields.update(stage=Stage.HELD, reason=f"failed {attempts} times: {exc}")
    run.store.update(name, **fields)
    log.error("%s: %s", name, exc)
    return Outcome(name, "error", str(exc), error=True)


def run_once(cfg: Config, deps: Deps | None = None) -> list[Outcome]:
    deps = deps or Deps()
    outcomes: list[Outcome] = []
    with _run_lock(cfg.paths.state_file):
        run = _Run(cfg, deps, StateStore(cfg.paths.state_file))
        if not cfg.paths.watch_dir.is_dir():
            raise FileNotFoundError(f"watch dir does not exist: {cfg.paths.watch_dir}")

        for path in sorted(p for p in cfg.paths.watch_dir.iterdir() if p.is_file()):
            plan = plan_recording(path.name, cfg.schedule)
            if plan is None:
                continue  # not a recording: ignored entirely, not even recorded
            try:
                outcomes.append(_advance(run, path, plan))
            except Exception as exc:  # noqa: BLE001 - one bad file mustn't stop the rest
                outcomes.append(_record_failure(run, path.name, exc))

        # Uploaded but cleanup interrupted after the original was moved.
        for name, rec in run.store.items():
            if rec.get("stage") == Stage.UPLOADED.value and not (cfg.paths.watch_dir / name).exists():
                _finish(run, name, rec)
                outcomes.append(Outcome(name, "done", rec.get("video_id", "")))
    return outcomes


def release(cfg: Config, name: str, trim_seconds: float) -> dict:
    """Clear a hold so the next run processes ``name`` with a manual trim."""
    with _run_lock(cfg.paths.state_file):
        store = StateStore(cfg.paths.state_file)
        rec = store.get(name)
        if rec is None:
            raise KeyError(f"{name} is not in the state file")
        if rec.get("stage") != Stage.HELD.value:
            raise ValueError(f"{name} is {rec.get('stage')}, not held")
        src = cfg.paths.watch_dir / name
        st = src.stat()
        return store.update(
            name,
            stage=Stage.SEEN,
            size=st.st_size,
            mtime=st.st_mtime,
            release={"trim_seconds": trim_seconds},
            attempts=0,
            reason=None,
        )
