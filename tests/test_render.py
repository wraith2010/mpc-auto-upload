from __future__ import annotations

import subprocess
from pathlib import Path

from service_upload.config import RenderSettings
from service_upload.render import RenderJob, build_command, partial_path, render

SETTINGS = RenderSettings()


def job(trim, ffmpeg="ffmpeg", tmp=Path("/w")):
    return RenderJob(tmp / "rec.mp4", tmp / "intro.mp4", tmp / "out.mp4", trim, SETTINGS, ffmpeg)


def graph(cmd):
    return cmd[cmd.index("-filter_complex") + 1]


def test_trim_seeks_the_recording_only():
    cmd = build_command(job(838.0))
    ss = cmd.index("-ss")
    inputs = [i for i, a in enumerate(cmd) if a == "-i"]
    assert inputs[0] < ss < inputs[1]  # after the intro input, before the recording
    assert cmd[ss + 1] == "838.000"


def test_no_trim_has_no_seek():
    assert "-ss" not in build_command(job(0))


def test_intro_first_fixed_eq_on_service_only_loudnorm_on_programme():
    g = graph(build_command(job(10)))
    assert "[iv][ia][sv][sa]concat=n=2" in g
    sv_chain = next(part for part in g.split(";") if part.endswith("[sv]"))
    iv_chain = next(part for part in g.split(";") if part.endswith("[iv]"))
    assert SETTINGS.eq in sv_chain and "eq=" not in iv_chain
    assert f"[cat]{SETTINGS.loudnorm}[a]" in g


def test_writes_to_partial_file():
    j = job(0)
    assert build_command(j, partial_path(j.output))[-1].endswith("out.partial.mp4")


def test_real_render_with_ffmpeg(tmp_path, ffmpeg_exe):
    """Render tiny synthetic clips end to end through the real ffmpeg."""

    def synth(name, seconds, size, colour):
        out = tmp_path / name
        subprocess.run(
            [
                ffmpeg_exe,
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={colour}:s={size}:r=25:d={seconds}",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency=440:sample_rate=44100:duration={seconds}",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                "-shortest",
                str(out),
            ],
            check=True,
        )
        return out

    intro = synth("intro.mp4", 2, "640x360", "blue")
    rec = synth("rec.mp4", 6, "320x240", "gray")
    small = RenderSettings(width=320, height=180, fps=25, preset="ultrafast")
    j = RenderJob(rec, intro, tmp_path / "work" / "out.mp4", 3.0, small, ffmpeg_exe)
    render(j)
    assert j.output.exists() and not partial_path(j.output).exists()
    probe = subprocess.run([ffmpeg_exe, "-i", str(j.output)], capture_output=True, text=True)
    # ~2 s intro + ~3 s of trimmed recording
    dur = probe.stderr.split("Duration: ")[1].split(",")[0]
    _h, m, s = dur.split(":")
    assert 4.5 <= float(s) + 60 * int(m) <= 5.6
    assert "320x180" in probe.stderr
