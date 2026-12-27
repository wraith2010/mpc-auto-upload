"""Speech to text with word timings, on this machine (faster-whisper). No audio leaves it."""

from __future__ import annotations

import logging
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

MODEL = "small.en"
RATE = 16000


@dataclass(frozen=True)
class Word:
    start: float  # seconds into the recording
    end: float
    text: str


def read_audio(source: Path, start: float, ffmpeg: str = "ffmpeg") -> np.ndarray:
    """Mono 16 kHz samples from ``start`` to the end."""
    with tempfile.TemporaryFile() as out:
        cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-i", str(source)]
        cmd += ["-vn", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1"]
        r = subprocess.run(cmd, stdout=out, stderr=subprocess.PIPE)
        if r.returncode:
            raise RuntimeError(f"couldn't read the sound of {source.name}: {r.stderr.decode(errors='replace')[-500:]}")
        out.seek(0)
        return np.frombuffer(out.read(), dtype=np.float32)


def transcribe(source: Path, start: float, model_dir: Path, ffmpeg: str = "ffmpeg", model: str = MODEL) -> list[Word]:
    """Every word spoken from ``start`` on. The model is downloaded to ``model_dir`` the first time."""
    from faster_whisper import WhisperModel

    audio = read_audio(source, start, ffmpeg)
    log.info("%s: transcribing %.0f minutes of audio (this takes a while)", source.name, len(audio) / RATE / 60)
    whisper = WhisperModel(model, device="cpu", compute_type="int8", download_root=str(model_dir))
    segments, _ = whisper.transcribe(audio, language="en", word_timestamps=True, vad_filter=True)
    words: list[Word] = []
    report = 600.0
    for seg in segments:
        words += [Word(round(start + w.start, 2), round(start + w.end, 2), w.word.strip()) for w in seg.words or []]
        if seg.end >= report:
            log.info("%s: transcribed %.0f minutes so far", source.name, seg.end / 60)
            report += 600.0
    return words
