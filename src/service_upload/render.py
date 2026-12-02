"""ffmpeg rendering: trim, prepend intro, fixed colour preset, loudness."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .config import RenderSettings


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
    cmd = [job.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error", "-stats", "-i", str(job.intro)]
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


def render(job: RenderJob) -> None:
    """Render to a ``.partial.mp4`` beside the output, then rename atomically,
    so a crash never leaves something that looks like a finished render."""
    job.output.parent.mkdir(parents=True, exist_ok=True)
    tmp = partial_path(job.output)
    proc = subprocess.run(build_command(job, tmp), capture_output=True, text=True)
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RenderError(f"ffmpeg exited {proc.returncode}: {proc.stderr.strip()[-1000:]}")
    os.replace(tmp, job.output)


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
