"""Cut one short out of a recording: vertical crop, captions, logo and ending card."""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import media, reframe
from .config import RenderSettings
from .transcribe import Word

WIDTH, HEIGHT = 1080, 1920
CARD_SECONDS = 3.0
MAX_CARD_SECONDS = 10.0
CAPTION_WORDS, CAPTION_CHARS = 4, 24
FONT = "DejaVu Sans"  # fonts-dejavu-core, installed by deploy/install.sh


@dataclass(frozen=True)
class ShortJob:
    source: Path
    output: Path
    start: float
    end: float
    words: list[Word]
    settings: RenderSettings
    card_title: str
    card_lines: str
    card_media: Path | None = None
    logo: Path | None = None
    framing: str = "follow"
    nudge: float = 0.0
    ffmpeg: str = "ffmpeg"


def _ass_time(seconds: float) -> str:
    cs = max(0, round(seconds * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def _ass_text(text: str) -> str:
    # Braces would start ASS override tags, and backslashes escapes.
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def _ass(styles: list[str], events: list[str]) -> str:
    return "\n".join(
        [
            "[Script Info]",
            "ScriptType: v4.00+",
            f"PlayResX: {WIDTH}",
            f"PlayResY: {HEIGHT}",
            "WrapStyle: 0",
            "[V4+ Styles]",
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, "
            "Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding",
            *styles,
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
            *events,
            "",
        ]
    )


def _style(name: str, size: int, align: int, margin_v: int) -> str:
    return (
        f"Style: {name},{FONT},{size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,5,1,"
        f"{align},80,80,{margin_v},1"
    )


def captions(words: list[Word], start: float, end: float) -> str:
    """A few words at a time, timed to the speech, above where YouTube puts its own buttons."""
    groups: list[list[Word]] = []
    for w in (w for w in words if w.end > start + 0.05 and w.start < end - 0.05):
        g = groups[-1] if groups else None
        if (
            g is None
            or len(g) >= CAPTION_WORDS
            or len(" ".join(x.text for x in [*g, w])) > CAPTION_CHARS
            or w.start - g[-1].end > 0.6
            or g[-1].text.endswith((".", "?", "!", ","))
        ):
            groups.append([w])
        else:
            g.append(w)
    events = []
    for i, g in enumerate(groups):
        a = g[0].start - start
        b = min(g[-1].end - start + 0.25, end - start)
        if i + 1 < len(groups):
            b = min(b, groups[i + 1][0].start - start)
        text = _ass_text(" ".join(x.text for x in g))
        events.append(f"Dialogue: 0,{_ass_time(a)},{_ass_time(b)},Caption,,0,0,0,,{text}")
    return _ass([_style("Caption", 76, 2, 520)], events)


def card(title: str, lines: str) -> str:
    span = f"0:00:00.00,{_ass_time(CARD_SECONDS)}"
    body = r"\N".join(_ass_text(x) for x in lines.splitlines() if x.strip())
    events = [f"Dialogue: 0,{span},Title,,0,0,0,,{{\\pos(540,820)}}{_ass_text(title)}"]
    events.append(f"Dialogue: 0,{span},Body,,0,0,0,,{{\\pos(540,1120)}}{body}")
    return _ass([_style("Title", 82, 5, 0), _style("Body", 52, 5, 0)], events)


def _fit(extra: str = "") -> str:
    return (
        f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,"
        f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1{extra}"
    )


def build_command(job: ShortJob, output: Path, probe=media.probe) -> list[str]:
    """ffmpeg argv. Run it in the folder holding captions.ass, card.ass and crop.cmd."""
    s, length = job.settings, job.end - job.start
    fps = s.fps
    cmd = [job.ffmpeg, "-hide_banner", "-nostdin", "-y", "-v", "error"]
    cmd += ["-ss", f"{job.start:.3f}", "-t", f"{length:.3f}", "-i", str(job.source)]
    inputs = 1

    def add(*args: str) -> int:
        nonlocal inputs
        cmd.extend(args)
        inputs += 1
        return inputs - 1

    silence = "anullsrc=r=48000:cl=stereo"
    if job.card_media is None:
        card_v = add("-f", "lavfi", "-t", str(CARD_SECONDS), "-i", f"color=c=0x1b1f2a:s={WIDTH}x{HEIGHT}:r={fps}")
        card_a = add("-f", "lavfi", "-t", str(CARD_SECONDS), "-i", silence)
        card_filter = f"[{card_v}:v]ass=card.ass,setsar=1"
    else:
        if job.card_media.suffix.lower() in media.IMAGE:
            card_v = add("-loop", "1", "-framerate", str(fps), "-t", str(CARD_SECONDS), "-i", str(job.card_media))
            card_a = add("-f", "lavfi", "-t", str(CARD_SECONDS), "-i", silence)
        else:
            info = probe(job.card_media, job.ffmpeg)
            seconds = min(info.duration or CARD_SECONDS, MAX_CARD_SECONDS)
            card_v = add("-t", f"{seconds:.3f}", "-i", str(job.card_media))
            card_a = card_v if info.audio else add("-f", "lavfi", "-t", f"{seconds:.3f}", "-i", silence)
        card_filter = f"[{card_v}:v]{_fit()}"

    graph = [
        f"[0:v]fps={fps},sendcmd=f=crop.cmd,crop=w='min(iw,trunc(ih*9/32)*2)':h=ih,{_fit()},{s.eq},ass=captions.ass[main]"
    ]
    last = "main"
    if job.logo is not None:
        logo = add("-i", str(job.logo))
        graph.append(f"[{logo}:v]scale=220:-1[logo]")
        graph.append(f"[{last}][logo]overlay=W-w-48:90[branded]")
        last = "branded"
    audio = "aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo"
    fade = f"afade=t=in:d=0.15,afade=t=out:st={max(0.0, length - 0.3):.3f}:d=0.3"
    graph += [
        f"[{last}]format=yuv420p[mv]",
        f"[0:a]{s.loudnorm},{audio},{fade}[ma]",
        f"{card_filter},fps={fps},format=yuv420p[cv]",
        f"[{card_a}:a]{audio}[ca]",
        "[mv][ma][cv][ca]concat=n=2:v=1:a=1[v][a]",
    ]
    cmd += ["-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]"]
    cmd += ["-c:v", "libx264", "-preset", s.preset, "-crf", str(s.crf)]
    cmd += ["-c:a", "aac", "-b:a", s.audio_bitrate, "-ar", "48000", "-movflags", "+faststart", "-f", "mp4", str(output)]
    return cmd


def render(job: ShortJob, detector: reframe.Detector | None = None) -> None:
    job.output.parent.mkdir(parents=True, exist_ok=True)
    partial = job.output.with_name(job.output.stem + ".partial.mp4").resolve()
    path = reframe.crop_path(
        job.source, job.start, job.end - job.start, job.framing, job.nudge, job.ffmpeg, detector=detector
    )
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        # Relative names in the filter graph, so no path needs escaping.
        (work / "crop.cmd").write_text(reframe.commands(path, job.settings.fps), encoding="ascii")
        (work / "captions.ass").write_text(captions(job.words, job.start, job.end), encoding="utf-8")
        (work / "card.ass").write_text(card(job.card_title, job.card_lines), encoding="utf-8")
        r = subprocess.run(build_command(job, partial), cwd=work, capture_output=True, text=True, errors="replace")
    if r.returncode:
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg exited {r.returncode}: {r.stderr.strip()[-1000:]}")
    os.replace(partial, job.output)
