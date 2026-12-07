"""Find where a looping pre-roll stops playing in a recording.

Before the service, a pre-roll loops on-stream. The reference loop comes from
one of two places:

- a file of the pre-roll, if one is configured; or
- the recording itself (``reference=None``). The opening minutes are the
  pre-roll cycling, so the lag at which that audio best repeats is the loop
  length, and one cycle of it is the reference. See ``learn_loop``. Nothing
  to keep up to date when the pre-roll changes, and the reference has been
  through the same stream, codec and room as the rest of the recording.

This module decodes the audio of both, turns them into log-mel spectrogram
frames, and asks, for every frame of the recording: "does this frame and the
couple of seconds around it line up with *some* stretch of the reference
loop?" The answer is high while the pre-roll plays and drops when live audio
takes over. The last sustained high run ends at the trim point.

Steps:

1. **Features.** Mono 16 kHz audio -> STFT -> mel bands -> log, floored
   relative to each frame's peak, mean-removed and L2-normalised. The
   normalisation makes the match gain- and codec-tolerant: a different
   bitrate, a volume change or a noise floor under the loud bands doesn't
   change which bands dominate a frame.
2. **Similarity.** Cosine similarity of every recording frame against every
   reference frame, rearranged by *lag*. While the loop plays continuously the
   correct lag is constant, so matches lie on a diagonal (modulo the loop
   length, because the reference wraps).
3. **Diagonal smoothing.** Average along each diagonal over
   ``SMOOTH_SECONDS``. A single frame can match by coincidence; two seconds
   of frames in the right order essentially can't. The per-frame score is
   the best smoothed lag.
4. **Adaptive threshold.** Otsu's method splits the scores into "matching"
   and "not matching" for *this* recording, so the threshold follows room
   noise and stream bitrate. If the two groups aren't clearly separated, or
   the matching group isn't a strong match, we refuse. With a learned loop the
   threshold also has a fixed floor (``MIN_LEARNED_THRESHOLD``).
5. **Run logic.** The trim point is the end of the last matching run that
   lasts at least ``MIN_RUN_SECONDS``, provided at least ``MIN_TAIL_SECONDS``
   of non-matching audio follows it. Otherwise we refuse.

Refusing is a normal outcome. The caller falls back to the clock or holds
the file for review; this module never guesses.

Audio is decoded in chunks and the similarity is computed in blocks of
frames, so memory stays bounded for an hour-long search window.

The module depends only on numpy and an ``ffmpeg`` binary.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

# --- Feature extraction -----------------------------------------------------
SAMPLE_RATE = 16_000
N_FFT = 1024  # 64 ms window
HOP = 512  # 32 ms hop
N_MELS = 40
FMIN = 60.0
FMAX = 7_600.0
DYNAMIC_RANGE_FLOOR = 1e-4  # floor each frame at -40 dB relative to its peak band
FRAME_RATE = SAMPLE_RATE / HOP  # frames per second (31.25)

# --- Matching ---------------------------------------------------------------
SMOOTH_SECONDS = 2.0  # diagonal smoothing length
BLOCK_FRAMES = 1024  # recording frames per similarity block (bounds memory)
READ_CHUNK_SECONDS = 60  # audio decoded per read from ffmpeg

# --- Decision ---------------------------------------------------------------
MIN_CONTRAST = 0.15  # matching vs non-matching mean score must differ this much
MIN_MATCH_SCORE = 0.75  # mean score of the matching group must reach this
# (on synthetic audio, unrelated music scores ~0.6-0.7 and the pre-roll ~0.95)
MIN_RUN_SECONDS = 20.0  # shorter pre-roll runs don't count
MIN_TAIL_SECONDS = 20.0  # non-matching audio required after the transition
MAX_GAP_SECONDS = 1.0  # dropouts this short inside a run are bridged
OTSU_BINS = 64

# --- Learning the loop from the recording -------------------------------------
LEARN_MAX_SECONDS = 900.0  # use at most this much of the opening; must hold MIN_CYCLES of the loop (5:00 in 2026)
LEARN_SKIP_SECONDS = 2.0  # skip the first moments (encoder start-up, fades)
MIN_PERIOD_SECONDS = 15.0  # shorter repeats are beats and bars, not the loop
MIN_CYCLES = 2.0  # the opening must hold at least this many loops
# From 25 real services: the true loop repeats at 0.92-0.97, and the best wrong one (the same
# music a few bars out) at 0.83. Refuse anything that might be the latter.
MIN_LOOP_SCORE = 0.88
# The pre-roll matches its own loop at 0.95+, while worship music can pass 0.8 for a minute at a
# time. Otsu's split alone can land between quiet speech and music, and take music for pre-roll.
MIN_LEARNED_THRESHOLD = 0.9
MIN_PERIOD_PROMINENCE = 0.1  # loop-lag similarity must stand this far above the typical lag
PERIOD_TOLERANCE = 0.02  # prefer the shortest lag scoring this close to the best (not 2x, 3x the loop)


class DetectionError(RuntimeError):
    """Audio couldn't be decoded or the inputs are unusable."""


@dataclass(frozen=True)
class Detection:
    """Result of a search. ``end_seconds`` is None when detection refused."""

    end_seconds: float | None
    reason: str
    contrast: float = 0.0
    threshold: float = 0.0
    run_seconds: float = 0.0
    loop_seconds: float = 0.0  # length of the loop learned from the recording (0 with a reference file)

    @property
    def found(self) -> bool:
        return self.end_seconds is not None


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------


def _iter_pcm(path: Path, start: float, duration: float | None, ffmpeg: str):
    """Yield mono float32 sample chunks of ``path`` from ``start`` seconds."""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error"]
    if start > 0:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(path)]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise DetectionError(f"cannot run ffmpeg ({ffmpeg}): {exc}") from exc
    chunk_bytes = READ_CHUNK_SECONDS * SAMPLE_RATE * 4
    try:
        while True:
            data = proc.stdout.read(chunk_bytes)
            if not data:
                break
            usable = len(data) - (len(data) % 4)
            yield np.frombuffer(data[:usable], dtype="<f4")
    finally:
        proc.stdout.close()
        err = proc.stderr.read().decode(errors="replace")
        proc.stderr.close()
        rc = proc.wait()
    if rc != 0:
        raise DetectionError(f"ffmpeg failed decoding {path}: {err.strip()[-500:]}")


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------


def _hz_to_mel(f):
    return 2595.0 * np.log10(1.0 + np.asarray(f) / 700.0)


def _mel_to_hz(m):
    return 700.0 * (10.0 ** (np.asarray(m) / 2595.0) - 1.0)


def _mel_filterbank() -> np.ndarray:
    freqs = np.linspace(0.0, SAMPLE_RATE / 2, N_FFT // 2 + 1)
    hz = _mel_to_hz(np.linspace(_hz_to_mel(FMIN), _hz_to_mel(FMAX), N_MELS + 2))
    fb = np.zeros((N_MELS, freqs.size), dtype=np.float32)
    for m in range(N_MELS):
        lo, centre, hi = hz[m], hz[m + 1], hz[m + 2]
        up = (freqs - lo) / (centre - lo)
        down = (hi - freqs) / (hi - centre)
        fb[m] = np.maximum(0.0, np.minimum(up, down))
    return fb


_FILTERBANK = _mel_filterbank()
_WINDOW = np.hanning(N_FFT).astype(np.float32)


def _frames_to_features(frames: np.ndarray) -> np.ndarray:
    spec = np.abs(np.fft.rfft(frames * _WINDOW, axis=1)) ** 2
    mel = spec.astype(np.float32) @ _FILTERBANK.T
    peak = mel.max(axis=1, keepdims=True)
    logm = np.log10(np.maximum(mel, peak * DYNAMIC_RANGE_FLOOR) + 1e-12)
    logm -= logm.mean(axis=1, keepdims=True)
    norm = np.linalg.norm(logm, axis=1, keepdims=True)
    return (logm / np.maximum(norm, 1e-9)).astype(np.float32)


def _features_from_chunks(chunks) -> np.ndarray:
    """Streaming log-mel features: frame k starts at sample k * HOP."""
    out = []
    buf = np.zeros(0, dtype=np.float32)
    for chunk in chunks:
        buf = np.concatenate([buf, chunk])
        if buf.size < N_FFT:
            continue
        n = (buf.size - N_FFT) // HOP + 1
        frames = np.lib.stride_tricks.sliding_window_view(buf, N_FFT)[::HOP][:n]
        out.append(_frames_to_features(frames))
        buf = buf[n * HOP :]
    if not out:
        return np.zeros((0, N_MELS), dtype=np.float32)
    return np.concatenate(out)


def _reference_features(samples: np.ndarray) -> np.ndarray:
    """Features covering one full loop period, wrapping across the seam."""
    n = samples.size // HOP
    padded = np.concatenate([samples, samples[:N_FFT]])
    frames = np.lib.stride_tricks.sliding_window_view(padded, N_FFT)[::HOP][:n]
    return _frames_to_features(frames)


# ---------------------------------------------------------------------------
# Learning the loop
# ---------------------------------------------------------------------------


def _lag_similarity(feat: np.ndarray, max_lag: int) -> np.ndarray:
    """Mean cosine similarity of frame i to frame i + lag, for lag in 0..max_lag.

    Summed per-band autocorrelation via FFT, so the whole opening costs
    O(n log n) rather than an n x n similarity matrix.
    """
    n = feat.shape[0]
    size = 1 << (2 * n - 1).bit_length()
    spec = np.fft.rfft(feat.astype(np.float64), n=size, axis=0)
    power = (spec.real**2 + spec.imag**2).sum(axis=1)
    ac = np.fft.irfft(power, n=size)[: max_lag + 1]
    return ac / (n - np.arange(max_lag + 1))


def learn_loop(samples: np.ndarray) -> tuple[np.ndarray | None, float, str]:
    """One cycle of the loop playing in ``samples``: (cycle samples, seconds, reason).

    Returns (None, 0, why) when the audio doesn't clearly repeat.
    """
    feat = _features_from_chunks([samples])
    n = feat.shape[0]
    min_lag = round(MIN_PERIOD_SECONDS * FRAME_RATE)
    max_lag = int(n / MIN_CYCLES)
    if max_lag <= min_lag:
        return None, 0.0, f"only {n / FRAME_RATE:.0f}s of opening audio: too short to learn the pre-roll loop"
    sims = _lag_similarity(feat, max_lag)[min_lag:]
    best = float(sims.max())
    typical = float(np.median(sims))
    if best < MIN_LOOP_SCORE or best - typical < MIN_PERIOD_PROMINENCE:
        return None, 0.0, f"no repeating pre-roll in the opening audio (best repeat {best:.2f}, typical {typical:.2f})"
    # The loop repeats at 2x and 3x its length too; take the first peak that
    # scores about as well as the best.
    first = int(np.flatnonzero(sims >= best - PERIOD_TOLERANCE)[0])
    peak = first + int(np.argmax(sims[first : first + round(FRAME_RATE)]))
    lag = min_lag + peak
    return samples[: lag * HOP], lag / FRAME_RATE, "ok"


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def _match_scores(rec: np.ndarray, ref: np.ndarray) -> np.ndarray:
    """Best diagonally-smoothed similarity to the reference loop, per frame."""
    n, nr = rec.shape[0], ref.shape[0]
    half = round(SMOOTH_SECONDS * FRAME_RATE / 2)
    lags = np.arange(nr)
    scores = np.empty(n, dtype=np.float32)
    for b0 in range(0, n, BLOCK_FRAMES):
        b1 = min(n, b0 + BLOCK_FRAMES)
        a0, a1 = max(0, b0 - half), min(n, b1 + half)
        sim = rec[a0:a1] @ ref.T  # (frames, ref frames)
        rows = np.arange(a0, a1)
        # diag[i, d] = similarity of recording frame i to reference frame (i + d) mod nr
        diag = np.take_along_axis(sim, (rows[:, None] + lags[None, :]) % nr, axis=1)
        csum = np.vstack([np.zeros((1, nr), dtype=np.float64), np.cumsum(diag, axis=0, dtype=np.float64)])
        targets = np.arange(b0, b1)
        lo = np.maximum(targets - half, 0) - a0
        hi = np.minimum(targets + half + 1, n) - a0
        smoothed = (csum[hi] - csum[lo]) / (hi - lo)[:, None]
        scores[b0:b1] = smoothed.max(axis=1)
    return scores


def _otsu(x: np.ndarray) -> float:
    hist, edges = np.histogram(x, bins=OTSU_BINS)
    centres = (edges[:-1] + edges[1:]) / 2
    w0 = np.cumsum(hist)
    w1 = w0[-1] - w0
    m0 = np.cumsum(hist * centres)
    total = m0[-1]
    valid = (w0 > 0) & (w1 > 0)
    between = np.zeros_like(centres)
    mu0 = np.divide(m0, w0, out=np.zeros_like(centres), where=w0 > 0)
    mu1 = np.divide(total - m0, w1, out=np.zeros_like(centres), where=w1 > 0)
    between[valid] = w0[valid] * w1[valid] * (mu0[valid] - mu1[valid]) ** 2
    return float(edges[int(np.argmax(between)) + 1])


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """[start, end) index pairs of True runs."""
    padded = np.concatenate([[False], mask, [False]]).astype(np.int8)
    d = np.diff(padded)
    return list(zip(np.flatnonzero(d == 1), np.flatnonzero(d == -1), strict=False))


def _bridge(mask: np.ndarray, max_gap: int) -> np.ndarray:
    out = mask.copy()
    for s, e in _runs(~mask):
        if s > 0 and e < mask.size and e - s <= max_gap:
            out[s:e] = True
    return out


def decide(scores: np.ndarray, start: float = 0.0, min_threshold: float = 0.0) -> Detection:
    """Turn per-frame match scores into a transition time, or a refusal."""
    min_run = round(MIN_RUN_SECONDS * FRAME_RATE)
    min_tail = round(MIN_TAIL_SECONDS * FRAME_RATE)
    if scores.size < min_run + min_tail:
        return Detection(None, "search window too short")

    thr = max(_otsu(scores), min_threshold)
    high, low = scores[scores >= thr], scores[scores < thr]
    if high.size == 0 or low.size == 0:
        return Detection(None, "no separation in match scores", threshold=thr)
    contrast = float(high.mean() - low.mean())
    if contrast < MIN_CONTRAST:
        return Detection(
            None,
            "match scores are uniform: pre-roll absent or playing for the whole window",
            contrast=contrast,
            threshold=thr,
        )
    if high.mean() < MIN_MATCH_SCORE:
        return Detection(None, "no strong match to the pre-roll", contrast=contrast, threshold=thr)

    mask = _bridge(scores >= thr, round(MAX_GAP_SECONDS * FRAME_RATE))
    long_runs = [(s, e) for s, e in _runs(mask) if e - s >= min_run]
    if not long_runs:
        return Detection(None, "pre-roll run too short to count", contrast=contrast, threshold=thr)
    s, e = long_runs[-1]
    run_seconds = (e - s) / FRAME_RATE
    if scores.size - e < min_tail:
        return Detection(
            None,
            "pre-roll still playing at the end of the search window",
            contrast=contrast,
            threshold=thr,
            run_seconds=run_seconds,
        )
    # Boundary between last matching frame (e - 1) and first non-matching (e),
    # measured at frame centres.
    end = start + ((e - 0.5) * HOP + N_FFT / 2) / SAMPLE_RATE
    return Detection(end, "pre-roll end detected", contrast=contrast, threshold=thr, run_seconds=run_seconds)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _pcm(path: Path, start: float, duration: float | None, ffmpeg: str) -> np.ndarray:
    return np.concatenate(list(_iter_pcm(path, start, duration, ffmpeg)) or [np.zeros(0, np.float32)])


def find_preroll_end(
    recording: Path | str,
    reference: Path | str | None = None,
    search_start: float = 0.0,
    search_end: float | None = None,
    ffmpeg: str = "ffmpeg",
    learn_end: float | None = None,
) -> Detection:
    """Find where the looping pre-roll stops playing in ``recording``.

    ``reference`` is a file of the loop; None learns it from the recording's
    opening, up to ``learn_end`` seconds (which should be before the service
    could have started) and at most ``LEARN_MAX_SECONDS``.

    Only ``[search_start, search_end)`` seconds of the recording are examined.
    The returned ``end_seconds`` is absolute (from the start of the recording).
    """
    loop_seconds = 0.0
    if reference is None:
        end = LEARN_MAX_SECONDS if learn_end is None else min(LEARN_MAX_SECONDS, float(learn_end))
        opening = _pcm(Path(recording), LEARN_SKIP_SECONDS, max(0.0, end - LEARN_SKIP_SECONDS), ffmpeg)
        ref_samples, loop_seconds, why = learn_loop(opening)
        if ref_samples is None:
            return Detection(None, why)
    else:
        ref_samples = _pcm(Path(reference), 0.0, None, ffmpeg)
        if ref_samples.size < SMOOTH_SECONDS * 2 * SAMPLE_RATE:
            raise DetectionError(f"reference {reference} is too short or has no audio")
    ref = _reference_features(ref_samples)

    start = max(0.0, float(search_start))
    duration = None if search_end is None else max(0.0, float(search_end) - start)
    rec = _features_from_chunks(_iter_pcm(Path(recording), start, duration, ffmpeg))
    if rec.shape[0] == 0:
        return Detection(None, "no audio in search window", loop_seconds=loop_seconds)
    det = decide(_match_scores(rec, ref), start, MIN_LEARNED_THRESHOLD if loop_seconds else 0.0)
    if not loop_seconds:
        return det
    m, s = divmod(round(loop_seconds), 60)
    return replace(det, loop_seconds=loop_seconds, reason=f"{det.reason} ({m}:{s:02d} loop learned from the recording)")
