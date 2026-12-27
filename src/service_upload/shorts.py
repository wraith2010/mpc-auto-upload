"""Making shorts and publishing the ones someone approves.

Two jobs, run by their own systemd units so neither holds up a service upload:

* :func:`make` transcribes recordings, asks Claude for good moments and renders
  them as drafts. It can take an hour or more.
* :func:`publish` renders drafts that were edited and uploads approved shorts.

Nothing is uploaded unless :func:`approve` was called for that short, and then
only the very file that was approved.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

from . import media, shortrender, suggest, transcribe
from . import shorts_store as st
from .config import Config
from .limits import uploads_left
from .state import Stage, StateStore
from .transcribe import Word
from .upload import Uploader, YouTubeUploader

log = logging.getLogger(__name__)

MAX_JOB_ATTEMPTS = 3
MAKE_BUDGET_SECONDS = 4 * 3600  # systemd stops the job at 8 hours
MAX_SHORT_SECONDS = 180  # longer than this and YouTube doesn't treat it as a Short
EDITABLE = ("draft", "failed", "render")


class ShortError(ValueError):
    pass


def _default_uploader(cfg: Config) -> Uploader:
    return YouTubeUploader.from_files(cfg.youtube.client_secrets, cfg.youtube.token)


@dataclass
class Deps:
    transcribe: Callable[..., list[Word]] = transcribe.transcribe
    suggest: Callable[..., list[suggest.Clip]] = suggest.suggest
    render: Callable[[shortrender.ShortJob], None] = shortrender.render
    probe: Callable[[Path, str], media.Probe] = media.probe
    uploader_factory: Callable[[Config], Uploader] = _default_uploader


def file_of(cfg: Config, short_id: str) -> Path:
    return st.shorts_dir(cfg) / f"{short_id}.mp4"


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _update(cfg: Config, short_id: str, **changes) -> dict | None:
    with st.edit(cfg) as data:
        short = data["shorts"].get(short_id)
        if short is None:  # deleted meanwhile
            return None
        short.update(changes, updated=time.time())
        return dict(short)


def _get(data: dict, short_id: str) -> dict:
    short = data["shorts"].get(short_id)
    if short is None:
        raise ShortError("that short no longer exists")
    return short


# ------------------------------------------------------------------ making
def request(cfg: Config, recording: str) -> None:
    """Queue ``recording`` for shorts. Asking again replaces its unapproved drafts."""
    rec = StateStore(cfg.paths.state_file).get(recording)
    if rec is None or rec.get("stage") != Stage.DONE.value:
        raise ShortError(f"{recording} hasn't been uploaded yet")
    if not (cfg.paths.watch_dir / recording).is_file():
        raise ShortError(f"{recording} is not in the watch folder any more")
    with st.edit(cfg) as data:
        if data["jobs"].get(recording, {}).get("status") in ("queued", "working"):
            raise ShortError(f"shorts for {recording} are already on the way")
        data["jobs"][recording] = {"status": "queued", "queued_at": time.time()}


def _queue_new(cfg: Config) -> None:
    """Queue every service uploaded since shorts were switched on."""
    recordings = StateStore(cfg.paths.state_file).items()
    with st.edit(cfg) as data:
        if not st.load_settings(cfg).auto:
            return
        for name, rec in recordings:
            new = rec.get("stage") == Stage.DONE.value and (rec.get("uploaded_at") or 0) >= data["since"]
            if new and name not in data["jobs"]:
                data["jobs"][name] = {"status": "queued", "queued_at": time.time()}


def _words(cfg: Config, deps: Deps, recording: str, start: float) -> list[Word]:
    """The recording's transcript, made once and kept for edits and retries."""
    cache = st.shorts_dir(cfg) / "transcripts" / f"{Path(recording).stem}.json"
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if saved["start"] == start:
            return [Word(**w) for w in saved["words"]]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    source = cfg.paths.watch_dir / recording
    words = deps.transcribe(source, start, st.shorts_dir(cfg) / "models", cfg.tools.ffmpeg)
    cache.parent.mkdir(parents=True, exist_ok=True)
    tmp = cache.with_suffix(".tmp")
    tmp.write_text(json.dumps({"start": start, "words": [asdict(w) for w in words]}), encoding="utf-8")
    tmp.replace(cache)
    return words


def _render(cfg: Config, deps: Deps, short_id: str) -> None:
    """Render a short from its record, leaving it a draft (or failed, saying why)."""
    short = st.load(cfg)["shorts"].get(short_id)
    if short is None:
        return
    settings = st.load_settings(cfg)
    output = file_of(cfg, short_id)
    try:
        source = cfg.paths.watch_dir / short["recording"]
        if not source.is_file():
            raise ShortError("the recording is no longer in the watch folder")
        deps.render(
            shortrender.ShortJob(
                source=source,
                output=output,
                start=short["start"],
                end=short["end"],
                words=_words(cfg, deps, short["recording"], short["transcript_start"]),
                settings=cfg.render,
                card_title=settings.card_title,
                card_lines=settings.card_lines,
                card_media=media.find(cfg, settings.card_media),
                logo=media.find(cfg, settings.logo),
                framing=short.get("framing", "follow"),
                nudge=short.get("nudge", 0.0),
                ffmpeg=cfg.tools.ffmpeg,
            )
        )
        done = {"status": "draft", "sha256": digest(output), "error": None}
    except Exception as exc:
        log.error("short %s: render failed: %s", short_id, exc)
        done = {"status": "failed", "sha256": None, "error": str(exc)[-1000:]}
    with st.edit(cfg) as data:
        now = data["shorts"].get(short_id)
        if now is None:  # deleted while rendering
            output.unlink(missing_ok=True)
        elif any(now.get(k) != short.get(k) for k in ("start", "end", "framing", "nudge")):
            now["status"] = "render"  # edited while rendering: what was made is already out of date
        else:
            now.update(done, updated=time.time())


def _make_for(cfg: Config, deps: Deps, recording: str) -> int:
    rec = StateStore(cfg.paths.state_file).get(recording) or {}
    if not (cfg.paths.watch_dir / recording).is_file():
        raise ShortError("the recording is no longer in the watch folder")
    settings = st.load_settings(cfg)
    start = float(rec.get("trim_seconds") or 0.0)  # skip the pre-roll
    words = _words(cfg, deps, recording, start)
    clips = deps.suggest(words, settings.per_service, settings.key)
    ids = []
    with st.edit(cfg) as data:
        # Making them again: drop what was there, except what's approved or already published.
        for short_id, s in list(data["shorts"].items()):
            if s.get("recording") == recording and s["status"] in (*EDITABLE, "making"):
                del data["shorts"][short_id]
                file_of(cfg, short_id).unlink(missing_ok=True)
        for c in clips:
            short_id = secrets.token_hex(6)
            ids.append(short_id)
            data["shorts"][short_id] = {
                "source": "service",
                "recording": recording,
                "transcript_start": start,
                "start": c.start,
                "end": c.end,
                "title": c.title,
                "description": "\n\n".join(x for x in (c.description, settings.links) if x),
                "reason": c.reason,
                "framing": "follow",
                "nudge": 0.0,
                "status": "making",
                "created": time.time(),
            }
    for short_id in ids:
        _render(cfg, deps, short_id)
    return len(ids)


def make(cfg: Config, deps: Deps | None = None) -> int:
    """Work through the queue. Returns how many recordings failed."""
    deps = deps or Deps()
    failed = 0
    with st.job_lock(cfg, "make"):
        with st.edit(cfg) as data:  # anything "working" was cut off: try again, but not forever
            for job in data["jobs"].values():
                if job["status"] == "working":
                    job["status"] = "queued" if job.get("attempts", 0) < MAX_JOB_ATTEMPTS else "failed"
                    job["error"] = "the job was interrupted"
            for short in data["shorts"].values():
                if short["status"] == "making":
                    short["status"] = "render"
        _queue_new(cfg)
        if not st.load_settings(cfg).key:
            if any(j["status"] == "queued" for j in st.load(cfg)["jobs"].values()):
                log.warning("shorts are waiting for an Anthropic API key: add one on the dashboard's Shorts page")
            return 0
        started, tried = time.monotonic(), set()
        while time.monotonic() - started < MAKE_BUDGET_SECONDS:
            with st.edit(cfg) as data:
                queued = [n for n, j in data["jobs"].items() if j["status"] == "queued" and n not in tried]
                if not queued:
                    break
                name = min(queued, key=lambda n: data["jobs"][n]["queued_at"])
                job = data["jobs"][name]
                job.update(status="working", attempts=job.get("attempts", 0) + 1, error=None)
            tried.add(name)
            try:
                count = _make_for(cfg, deps, name)
                result = {"status": "done", "count": count, "done_at": time.time()}
                log.info("%s: %d short(s) ready to review", name, count)
            except Exception as exc:
                log.error("%s: making shorts failed: %s", name, exc)
                again = job["attempts"] < MAX_JOB_ATTEMPTS
                result = {"status": "queued" if again else "failed", "error": str(exc)[-1000:]}
                failed += 1
            with st.edit(cfg) as data:
                data["jobs"].setdefault(name, {"queued_at": time.time()}).update(result)
    return failed


# -------------------------------------------------------------- reviewing
def check_text(title: str, description: str) -> tuple[str, str]:
    title, description = title.strip(), description.replace("\r\n", "\n").strip()
    if not title:
        raise ShortError("give it a title")
    if len(title) > 100:
        raise ShortError(f"the title is {len(title)} characters; YouTube allows 100")
    if "<" in title + description or ">" in title + description:
        raise ShortError("YouTube doesn't allow < or > in titles and descriptions")
    if len(description.encode()) > 5000:
        raise ShortError("the description is too long")
    return title, description


def save(cfg: Config, short_id: str, title: str, description: str) -> None:
    title, description = check_text(title, description)
    with st.edit(cfg) as data:
        short = _get(data, short_id)
        if short["status"] not in EDITABLE:
            raise ShortError(f"it's {short['status']}, so it can't be changed")
        short.update(title=title, description=description)


def approve(cfg: Config, short_id: str, title: str, description: str, seen_sha: str) -> None:
    """Approve the file the reviewer watched (``seen_sha``) for publishing, with this title and description."""
    title, description = check_text(title, description)
    with st.edit(cfg) as data:
        short = _get(data, short_id)
        if short["status"] != "draft":
            raise ShortError(f"it's {short['status']}, so it can't be published")
        if not seen_sha or seen_sha != short.get("sha256"):
            raise ShortError("the video has changed since this page loaded: reload and watch it again")
        short.update(title=title, description=description, status="approved", approved_sha=seen_sha, error=None)


def unapprove(cfg: Config, short_id: str) -> None:
    with st.edit(cfg) as data:
        short = _get(data, short_id)
        if short["status"] != "approved":
            raise ShortError("it's no longer waiting to be published")
        short.update(status="draft", approved_sha=None)


def adjust(cfg: Config, short_id: str, start: float, end: float, framing: str, nudge: float) -> None:
    """Change the cut or the crop of a short made from a service; it's rendered again."""
    if framing not in ("follow", "left", "center", "right"):
        raise ShortError("unknown framing")
    if not (0 <= start < end and 5 <= end - start <= MAX_SHORT_SECONDS):
        raise ShortError(f"a short must be 5 to {MAX_SHORT_SECONDS} seconds long")
    if not -0.5 <= nudge <= 0.5:
        raise ShortError("the nudge must be from -50 to 50")
    with st.edit(cfg) as data:
        short = _get(data, short_id)
        if short["source"] != "service" or short["status"] not in EDITABLE:
            raise ShortError("this short can't be re-rendered")
        short.update(start=start, end=end, framing=framing, nudge=nudge, status="render", sha256=None, error=None)


def delete(cfg: Config, short_id: str) -> None:
    with st.edit(cfg) as data:
        short = _get(data, short_id)
        if short["status"] in ("publishing", "published"):
            raise ShortError("it's on YouTube (or on its way): remove it in YouTube Studio")
        del data["shorts"][short_id]
    file_of(cfg, short_id).unlink(missing_ok=True)


def add_finished(cfg: Config, name: str, src: BinaryIO, length: int, probe=media.probe) -> str:
    """Take in a finished vertical video, unchanged, as a draft to review."""
    name = media.clean_name(name)
    if Path(name).suffix.lower() != ".mp4":
        raise ShortError("a finished short must be an mp4")
    short_id = secrets.token_hex(6)
    path = file_of(cfg, short_id)
    media.receive(src, length, path)
    try:
        info = probe(path, cfg.tools.ffmpeg)
        if not info.vertical:
            raise ShortError(f"that video is {info.width}x{info.height}, not vertical")
        if not 0 < info.duration <= MAX_SHORT_SECONDS:
            raise ShortError(f"that video is {info.duration:.0f}s long; a short is at most {MAX_SHORT_SECONDS}s")
        sha = digest(path)
        with st.edit(cfg) as data:
            if any(s.get("sha256") == sha for s in data["shorts"].values()):
                raise ShortError("that video is already on the Shorts page")
            data["shorts"][short_id] = {
                "source": "finished",
                "name": name,
                "title": Path(name).stem.replace("_", " ")[:100],
                "description": st.load_settings(cfg).links,
                "status": "draft",
                "sha256": sha,
                "created": time.time(),
            }
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return short_id


# ------------------------------------------------------------- publishing
def publish(cfg: Config, deps: Deps | None = None) -> int:
    """Render edited drafts, then upload approved shorts. Returns how many failed."""
    deps = deps or Deps()
    failed = 0
    with st.job_lock(cfg, "publish"):
        with st.edit(cfg) as data:
            for short in data["shorts"].values():
                if short["status"] == "publishing":  # cut off mid-upload: never retry blind
                    short.update(
                        status="draft",
                        approved_sha=None,
                        error="The upload was interrupted and may or may not have gone through. Check YouTube "
                        "Studio before publishing again.",
                    )
        for short_id, short in st.load(cfg)["shorts"].items():
            if short["status"] == "render":
                _render(cfg, deps, short_id)

        approved = [(i, s) for i, s in st.load(cfg)["shorts"].items() if s["status"] == "approved"]
        uploader = None
        for short_id, _ in sorted(approved, key=lambda item: item[1].get("created", 0)):
            if not uploads_left(cfg, StateStore(cfg.paths.state_file)):
                log.info("today's upload limit is used up; approved shorts wait until tomorrow")
                break
            path = file_of(cfg, short_id)
            with st.edit(cfg) as data:
                short = data["shorts"].get(short_id)
                if short is None or short["status"] != "approved":
                    continue  # the approval was withdrawn meanwhile
                if not path.is_file() or digest(path) != short.get("approved_sha"):
                    short.update(status="draft", approved_sha=None, error="The file changed after it was approved.")
                    continue
                short["status"] = "publishing"
            try:
                uploader = uploader or deps.uploader_factory(cfg)
                video_id = uploader.upload(
                    path,
                    title=short["title"],
                    description=short["description"],
                    tags=cfg.youtube.tags,
                    category_id=cfg.youtube.category_id,
                )
            except Exception as exc:
                log.error("short %s: upload failed: %s", short_id, exc)
                _update(
                    cfg,
                    short_id,
                    status="draft",
                    approved_sha=None,
                    error=f"Upload failed: {str(exc)[-600:]}. Check YouTube Studio, then publish again.",
                )
                failed += 1
                continue
            _update(cfg, short_id, status="published", video_id=video_id, uploaded_at=time.time(), error=None)
            log.info("short %s published as %r (video %s)", short_id, short["title"], video_id)
    return failed
