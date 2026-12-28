from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from service_upload import render as render_mod
from service_upload.config import RenderSettings
from service_upload.render import ProgressLog, RenderError, RenderJob, about, build_command, partial_path, render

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


# --- progress and time left ---------------------------------------------------


def reports(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "service_upload.render"]


def feed(p, done):
    p.feed(f"out_time_us={int(done * 1e6)}")
    p.feed("progress=continue")


def test_progress_estimates_time_left(caplog):
    caplog.set_level("INFO")
    now = [1000.0]
    p = ProgressLog("rec.mp4", 4000.0, clock=lambda: now[0])
    p.feed("out_time_us=N/A")
    p.feed("progress=continue")
    now[0] += 10
    feed(p, 20)
    assert reports(caplog) == []  # too soon to say
    now[0] += 490
    feed(p, 1000)  # 1000s of video in 500s: 2x, so 3000s more takes 1500s
    assert len(reports(caplog)) == 1
    assert (
        "rendering 25%, about 25 min left, done around " in reports(caplog)[0] and "(2.0x speed)" in reports(caplog)[0]
    )
    now[0] += 60
    feed(p, 1120)
    assert len(reports(caplog)) == 1  # not on every update
    now[0] += 60
    feed(p, 1240)
    assert len(reports(caplog)) == 2


def test_progress_without_a_known_length(caplog):
    caplog.set_level("INFO")
    now = [0.0]
    p = ProgressLog("rec.mp4", None, clock=lambda: now[0])
    now[0] = 600
    feed(p, 300)
    assert "5 min of video done (0.5x speed)" in reports(caplog)[0]


@pytest.mark.parametrize(("s", "text"), [(5, "1 min"), (2880, "48 min"), (3599, "1 h 0 min"), (3900, "1 h 5 min")])
def test_about(s, text):
    assert about(s) == text


def test_real_ffmpeg_reports_progress(tmp_path, ffmpeg_exe, caplog, monkeypatch):
    caplog.set_level("INFO")
    monkeypatch.setattr(render_mod, "FIRST_REPORT_SECONDS", 0)
    monkeypatch.setattr(render_mod, "output_seconds", lambda job: 40.0)
    clip = tmp_path / "c.mp4"
    src = ["-f", "lavfi", "-i", "testsrc=s=640x360:r=25:d=20", "-f", "lavfi", "-i", "sine=duration=20"]
    subprocess.run([ffmpeg_exe, "-v", "error", *src, "-preset", "ultrafast", str(clip)], check=True)
    real = build_command
    monkeypatch.setattr(
        render_mod, "build_command", lambda j, o: [("0.2" if a == "5" else a) for a in real(j, o)]
    )  # report often enough for a short clip
    j = RenderJob(clip, clip, tmp_path / "out.mp4", 0, RenderSettings(width=640, height=360, fps=25), ffmpeg_exe)
    render(j)
    assert j.output.exists()
    assert any("% " in m or "%," in m for m in reports(caplog)), reports(caplog)
    assert "render finished" in reports(caplog)[-1]


def test_failed_render_still_says_why(tmp_path, ffmpeg_exe):
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"not a video")
    j = RenderJob(bad, bad, tmp_path / "out.mp4", 0, SETTINGS, ffmpeg_exe)
    with pytest.raises(RenderError, match="Invalid data"):
        render(j)
    assert not j.output.exists() and not partial_path(j.output).exists()


def test_a_render_that_would_fill_the_disk_is_not_started(tmp_path, monkeypatch):
    from service_upload import render as mod
    from service_upload.config import RenderSettings

    source = tmp_path / "in.mp4"
    source.write_bytes(b"x" * 1000)
    job = mod.RenderJob(source, tmp_path / "intro.mp4", tmp_path / "work" / "out.mp4", 0.0, RenderSettings())
    asked, free = [], [mod.KEEP_FREE + 999]

    def usage(folder):
        asked.append(folder)
        return type("Usage", (), {"free": free[0]})()

    monkeypatch.setattr(mod.shutil, "disk_usage", usage)
    monkeypatch.setattr(mod, "_run_ffmpeg", lambda *a: pytest.fail("ffmpeg was started"))
    with pytest.raises(mod.RenderError, match="not enough room"):
        mod.render(job)
    assert asked == [tmp_path / "work"]  # the disk rendered to, not the one with the recordings
    mod.partial_path(job.output).write_bytes(b"x")  # left by a cut-off render: replaced, so it doesn't count
    mod.check_space(job)
