from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest


def find_ffmpeg() -> str | None:
    """System ffmpeg if present, else the binary bundled with imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


@pytest.fixture(scope="session")
def ffmpeg_exe() -> str:
    exe = find_ffmpeg()
    if not exe:
        pytest.skip("ffmpeg not available (install ffmpeg or `pip install imageio-ffmpeg`)")
    return exe


# ---------------------------------------------------------------------------
# Synthetic audio
# ---------------------------------------------------------------------------

SR = 48_000


def tone_sequence(
    seed: int,
    seconds: float,
    note_seconds: float,
    midi_range: tuple[int, int],
    *,
    drift: bool = False,
    vibrato: bool = False,
) -> np.ndarray:
    """A melody of harmonic tones with per-note envelopes."""
    rng = np.random.default_rng(seed)
    n = round(seconds * SR)
    t = np.arange(n) / SR
    note_idx = (t // note_seconds).astype(int)
    notes = rng.integers(midi_range[0], midi_range[1], size=note_idx.max() + 1)
    f0 = 440.0 * 2.0 ** ((notes[note_idx] - 69) / 12.0)
    if drift:  # slow pitch wander, +/- 30 cents
        f0 = f0 * 2.0 ** (0.3 * np.sin(2 * np.pi * t / 37.0) / 12.0)
    if vibrato:
        f0 = f0 * (1.0 + 0.006 * np.sin(2 * np.pi * 5.5 * t))
    phase = 2 * np.pi * np.cumsum(f0) / SR
    sig = sum(np.sin(h * phase) / h for h in (1, 2, 3))
    pos = (t % note_seconds) / note_seconds
    env = np.minimum(1.0, pos * 20.0) * np.exp(-2.0 * pos)
    out = sig * env
    return out / np.max(np.abs(out))


def write_wav(path: Path, samples: np.ndarray) -> Path:
    pcm = (np.clip(samples, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return path


def encode(ffmpeg: str, wav: Path, out: Path, codec: str, bitrate: str, rate: int) -> Path:
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-v",
            "error",
            "-y",
            "-i",
            str(wav),
            "-c:a",
            codec,
            "-b:a",
            bitrate,
            "-ar",
            str(rate),
            str(out),
        ],
        check=True,
    )
    return out


# Reference loop: deliberately not a multiple of the detector hop, so the
# loop seam is exercised.
LOOP_SECONDS = 20.37
PREROLL_PHASE = 7.3  # recording starts this far into the loop
TRANSITION = 47.7  # pre-roll is cut off here (7.3 + 47.7 = 55.0 -> mid-loop)
LIVE_SECONDS = 70.0
NOISE_DB = -35.0
SELF_PREROLL = 75.0  # ~3.7 loops before the transition
SELF_PREROLL_LONG = 150.0  # ~7.4 loops: the opening also repeats at 2x and 3x the loop


def reference_loop() -> np.ndarray:
    melody = tone_sequence(1, LOOP_SECONDS, 0.37, (55, 84))
    bass = tone_sequence(11, LOOP_SECONDS, 0.74, (36, 52))
    loop = 0.6 * melody + 0.3 * bass
    return 0.8 * loop / np.max(np.abs(loop))


def preroll_segment(seconds: float, phase: float = PREROLL_PHASE) -> np.ndarray:
    loop = reference_loop()
    reps = int(np.ceil((phase + seconds) / LOOP_SECONDS)) + 1
    tiled = np.tile(loop, reps)
    s = round(phase * SR)
    return 0.6 * tiled[s : s + round(seconds * SR)]  # stream mix is quieter


def live_segment(seconds: float) -> np.ndarray:
    voice = tone_sequence(2, seconds, 0.29, (50, 80), drift=True, vibrato=True)
    organ = tone_sequence(22, seconds, 1.1, (40, 60), drift=True)
    return 0.4 * voice + 0.25 * organ


def with_noise(x: np.ndarray, seed: int = 99) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return x + rng.normal(0, 10 ** (NOISE_DB / 20), x.size)


@pytest.fixture(scope="session")
def audio_dir(tmp_path_factory, ffmpeg_exe) -> Path:
    """Reference (AAC 192k/48k) and recordings (MP3 64k/44.1k), all in mp4."""
    d = tmp_path_factory.mktemp("audio")

    def make(name: str, samples: np.ndarray, codec: str, bitrate: str, rate: int) -> None:
        wav = write_wav(d / f"{name}.wav", samples)
        encode(ffmpeg_exe, wav, d / f"{name}.mp4", codec, bitrate, rate)
        wav.unlink()

    make("reference", reference_loop(), "aac", "192k", 48_000)
    rec_args = ("libmp3lame", "64k", 44_100)
    make("recording", with_noise(np.concatenate([preroll_segment(TRANSITION), live_segment(LIVE_SECONDS)])), *rec_args)
    make("live_only", with_noise(live_segment(90.0)), *rec_args)
    make("preroll_only", with_noise(preroll_segment(90.0)), *rec_args)
    make("short_preroll", with_noise(np.concatenate([preroll_segment(8.0), live_segment(80.0)])), *rec_args)
    # For learning the loop from the recording: several cycles before the service.
    make("cycles", with_noise(np.concatenate([preroll_segment(SELF_PREROLL), live_segment(70.0)])), *rec_args)
    make("many_cycles", with_noise(np.concatenate([preroll_segment(SELF_PREROLL_LONG), live_segment(60.0)])), *rec_args)
    return d
