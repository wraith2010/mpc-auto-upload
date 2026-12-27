"""Where to hold the vertical crop: follow whoever is speaking.

Positions are the centre of the crop as a fraction of the picture's width.
"""

from __future__ import annotations

import itertools
import logging
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

SAMPLE_FPS = 4.0
SAMPLE_WIDTH = 960
DEAD_ZONE = 0.05  # the camera holds still until the speaker moves this far
EASE = 0.35  # then closes this much of the gap per sample
CUT_DIFFERENCE = 30.0  # mean pixel change that means the camera angle switched
FIXED = {"left": 0.25, "center": 0.5, "right": 0.75}
MODEL = Path(__file__).with_name("models") / "face_detection_yunet_2023mar.onnx"


@dataclass(frozen=True)
class Face:
    x: float  # centre, 0..1
    size: float  # width, 0..1


Detector = Callable[[np.ndarray], list[Face]]


def yunet() -> Detector:
    import cv2

    net = cv2.FaceDetectorYN.create(str(MODEL), "", (320, 320), 0.7)

    def detect(frame: np.ndarray) -> list[Face]:
        h, w = frame.shape[:2]
        net.setInputSize((w, h))
        _, found = net.detect(frame)
        return [Face((f[0] + f[2] / 2) / w, f[2] / w) for f in ([] if found is None else found)]

    return detect


def frames(source: Path, start: float, seconds: float, ffmpeg: str = "ffmpeg") -> Iterator[np.ndarray]:
    """Sampled frames (BGR) from the clip."""
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{seconds:.3f}"]
    cmd += ["-i", str(source), "-an", "-vf", f"fps={SAMPLE_FPS},scale={SAMPLE_WIDTH}:-2"]
    cmd += ["-f", "image2pipe", "-c:v", "ppm", "pipe:1"]
    with tempfile.TemporaryFile() as out:
        r = subprocess.run(cmd, stdout=out, stderr=subprocess.PIPE)
        if r.returncode:
            raise RuntimeError(f"couldn't read frames of {source.name}: {r.stderr.decode(errors='replace')[-500:]}")
        out.seek(0)
        data = out.read()
    at = 0
    header = re.compile(rb"P6\s+(\d+)\s+(\d+)\s+255\s")
    while m := header.match(data, at):
        w, h = int(m[1]), int(m[2])
        rgb = np.frombuffer(data, np.uint8, w * h * 3, m.end()).reshape(h, w, 3)
        yield rgb[:, :, ::-1].copy()
        at = m.end() + w * h * 3


def follow(samples: list[list[Face]], cuts: set[int]) -> list[float]:
    """A steady camera path from the faces in each sample.

    ``cuts`` are the samples where the camera angle switches: the crop jumps there
    instead of panning.
    """
    bounds = sorted({0, len(samples), *cuts})
    path: list[float] = []
    for a, b in itertools.pairwise(bounds):
        # Who is being followed: start on the largest face, then stay with the nearest one.
        track: list[float | None] = []
        last: float | None = None
        for faces in samples[a:b]:
            if not faces:
                track.append(None)
                continue
            face = max(faces, key=lambda f: f.size) if last is None else min(faces, key=lambda f: abs(f.x - last))
            last = face.x
            track.append(face.x)
        seen = [x for x in track if x is not None]
        if not seen:  # nobody found: hold where we were, or the middle
            path += [path[-1] if path and a not in cuts else 0.5] * (b - a)
            continue
        camera = float(np.median(seen[: int(SAMPLE_FPS)]))
        moving = False
        for i in range(len(track)):
            near = [x for x in track[max(0, i - 2) : i + 3] if x is not None]
            if near:
                target = float(np.median(near))
                gap = abs(target - camera)
                moving = gap > DEAD_ZONE or (moving and gap > 0.01)
                if moving:
                    camera += (target - camera) * EASE
            path.append(camera)
    return path


def crop_path(
    source: Path,
    start: float,
    seconds: float,
    framing: str = "follow",
    nudge: float = 0.0,
    ffmpeg: str = "ffmpeg",
    detector: Detector | None = None,
) -> list[tuple[float, float, bool]]:
    """[(time in the clip, crop centre 0..1, jump)] for the whole clip."""

    def clamp(x: float) -> float:
        return min(1.0, max(0.0, x + nudge))

    if framing in FIXED:
        return [(0.0, clamp(FIXED[framing]), True)]
    detector = detector or yunet()
    samples, cuts, previous = [], set(), None
    for i, frame in enumerate(frames(source, start, seconds, ffmpeg)):
        small = frame[::8, ::8].mean(axis=2)
        if previous is not None and np.abs(small - previous).mean() > CUT_DIFFERENCE:
            cuts.add(i)
        previous = small
        samples.append(detector(frame))
    if not any(samples):
        log.warning("%s: no face found near %.0fs; framing the middle", source.name, start)
    path = follow(samples, cuts)
    return [(i / SAMPLE_FPS, clamp(x), i == 0 or i in cuts) for i, x in enumerate(path)] or [(0.0, clamp(0.5), True)]


def commands(path: list[tuple[float, float, bool]], fps: int) -> str:
    """An ffmpeg ``sendcmd`` script moving the crop along ``path``, frame by frame between samples."""
    lines = []

    def at(t: float, x: float) -> None:
        lines.append(f"{t:.4f} crop x 'clip({x:.5f}*iw-ow/2,0,iw-ow)';")

    for (t, x, _), (t2, x2, jump) in itertools.pairwise(path):
        at(t, x)
        if not jump and abs(x2 - x) > 1e-4:
            steps = round((t2 - t) * fps)
            for k in range(1, steps):
                at(t + k / fps, x + (x2 - x) * k / steps)
    at(path[-1][0], path[-1][1])
    return "\n".join(lines) + "\n"
