"""ffmpeg rendering: trim, prepend intro, fixed colour preset, loudness."""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import RenderSettings

log = logging.getLogger(__name__)

# How often a render reports in the log: soon after it starts, then now and then.
FIRST_REPORT_SECONDS = 30
REPORT_SECONDS = 120


# Room to leave on the disk after a render, and the least that counts as healthy between them.
KEEP_FREE = 2 * 1024**3
LOW_SPACE = 10 * 1024**3


class RenderError(RuntimeError):
    pass


@dataclass(frozen=True)
class RenderJob:
    source: Path
    intro: Path
    output: Path
    trim_seconds: float
    settings: RenderSettings
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"


def _normalise_video(label_in: str, label_out: str, s: RenderSettings, extra: str = "") -> str:
    chain = (
        f"[{label_in}]scale={s.width}:{s.height}:force_original_aspect_ratio=decrease,"
        f"pad={s.width}:{s.height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={s.fps}"
    )
    if extra:
        chain += f",{extra}"
    return chain + f",format=yuv420p[{label_out}]"


def _normalise_audio(label_in: str, label_out: str) -> str:
    return f"[{label_in}]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[{label_out}]"


def build_command(job: RenderJob, output: Path | None = None) -> list[str]:
    """ffmpeg argv for ``job``. Intro comes first; colour correction is applied
    to the service footage only (the intro is already branded); loudness
    normalisation is applied to the joined programme."""
    s = job.settings
    output = output or job.output
    cmd = [job.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-nostats"]
    cmd += ["-stats_period", "5", "-progress", "pipe:1", "-i", str(job.intro)]
    if job.trim_seconds > 0:
        cmd += ["-ss", f"{job.trim_seconds:.3f}"]
    cmd += ["-i", str(job.source)]
    graph = ";".join(
        [
            _normalise_video("0:v", "iv", s),
            _normalise_video("1:v", "sv", s, extra=s.eq),
            _normalise_audio("0:a", "ia"),
            _normalise_audio("1:a", "sa"),
            "[iv][ia][sv][sa]concat=n=2:v=1:a=1[v][cat]",
            f"[cat]{s.loudnorm}[a]",
        ]
    )
    cmd += [
        "-filter_complex",
        graph,
        "-map",
        "[v]",
        "-map",
        "[a]",
        "-c:v",
        "libx264",
        "-preset",
        s.preset,
        "-crf",
        str(s.crf),
        "-c:a",
        "aac",
        "-b:a",
        s.audio_bitrate,
        "-ar",
        "48000",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(output),
    ]
    return cmd


def partial_path(output: Path) -> Path:
    return output.with_name(output.stem + ".partial.mp4")


def about(seconds: float) -> str:
    """A rough length of time: '1 min', '48 min', '1 h 5 min'."""
    m = max(1, round(seconds / 60))
    return f"{m // 60} h {m % 60} min" if m >= 60 else f"{m} min"


def output_seconds(job: RenderJob) -> float | None:
    """How long the finished video will be, or None if that can't be worked out."""
    try:
        total = probe_duration(job.intro, job.ffprobe) + probe_duration(job.source, job.ffprobe) - job.trim_seconds
    except (RenderError, OSError) as exc:
        log.debug("no time estimate for %s: %s", job.source.name, exc)
        return None
    return total if total > 0 else None


class ProgressLog:
    """Turns ffmpeg's ``-progress`` output into an occasional log line with the time left."""

    def __init__(self, name: str, total: float | None, clock: Callable[[], float] = time.time):
        self.name, self.total, self.clock = name, total, clock
        self.started = clock()
        self.next_report = self.started + FIRST_REPORT_SECONDS
        self.done = 0.0  # seconds of video written so far

    def feed(self, line: str) -> None:
        key, _, value = line.strip().partition("=")
        if key == "out_time_us":
            with contextlib.suppress(ValueError):  # "N/A" until the first frame is out
                self.done = max(self.done, int(value) / 1e6)
        elif key == "progress" and value == "continue":
            self._report()

    def _report(self) -> None:
        now = self.clock()
        elapsed = now - self.started
        if now < self.next_report or self.done <= 0 or elapsed <= 0:
            return
        self.next_report = now + REPORT_SECONDS
        speed = self.done / elapsed
        if self.total is None:
            log.info("%s: rendering, %s of video done (%.1fx speed)", self.name, about(self.done), speed)
            return
        left = max(0.0, self.total - self.done) / speed
        finish = time.strftime("%I:%M %p", time.localtime(now + left)).lstrip("0")
        pct = min(99, int(self.done / self.total * 100))
        log.info(
            "%s: rendering %d%%, about %s left, done around %s (%.1fx speed)",
            self.name,
            pct,
            about(left),
            finish,
            speed,
        )


def _run_ffmpeg(cmd: list[str], progress: ProgressLog) -> tuple[int, str]:
    """Run to completion, following progress. Returns (exit code, stderr)."""
    # stderr goes to a file: a pipe nobody is reading could fill up and stall ffmpeg.
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=err, text=True, errors="replace"
        )
        try:
            for line in proc.stdout:
                progress.feed(line)
            code = proc.wait()
        except BaseException:
            proc.kill()
            proc.wait()
            raise
        finally:
            proc.stdout.close()
        err.seek(0)
        return code, err.read().decode("utf-8", "replace")


def disk_usage(folder: Path):
    """``shutil.disk_usage`` for the disk ``folder`` is on, or will be on once it's made."""
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    return shutil.disk_usage(folder)


def check_space(job: RenderJob) -> None:
    """Refuse a render that would probably fill the disk, rather than find out an hour in.

    The recording's own size stands in for the output's, which can't be known beforehand.
    """
    free = disk_usage(job.output.parent).free
    for old in (job.output, partial_path(job.output)):  # about to be replaced
        if old.is_file():
            free += old.stat().st_size
    need = job.source.stat().st_size + KEEP_FREE
    if free < need:
        raise RenderError(
            f"not enough room to render: {free / 1024**3:.1f} GB free on the disk with {job.output.parent}, "
            f"about {need / 1024**3:.1f} GB needed"
        )


def render(job: RenderJob) -> None:
    """Render to a ``.partial.mp4`` beside the output, then rename atomically,
    so a crash never leaves something that looks like a finished render."""
    job.output.parent.mkdir(parents=True, exist_ok=True)
    check_space(job)
    tmp = partial_path(job.output)
    progress = ProgressLog(job.source.name, output_seconds(job))
    code, stderr = _run_ffmpeg(build_command(job, tmp), progress)
    if code != 0:
        tmp.unlink(missing_ok=True)
        raise RenderError(f"ffmpeg exited {code}: {stderr.strip()[-1000:]}")
    os.replace(tmp, job.output)
    log.info("%s: render finished in %s", job.source.name, about(time.time() - progress.started))


def probe_duration(path: Path, ffprobe: str = "ffprobe") -> float:
    proc = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise RenderError(f"ffprobe failed on {path}: {proc.stderr.strip()[-500:]}")
    try:
        return float(proc.stdout.strip())
    except ValueError as exc:
        raise RenderError(f"ffprobe returned no duration for {path}") from exc


def tool_version(exe: str) -> str | None:
    """First line of ``exe -version``, or None if the tool isn't usable."""
    path = shutil.which(exe)
    if not path:
        return None
    try:
        out = subprocess.run([path, "-version"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.splitlines()[0] if out.returncode == 0 and out.stdout else None
