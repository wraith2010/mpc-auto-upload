"""The media folder (ending cards, logos, other clips), and reading video files.

Files can be added from the dashboard or copied into the folder directly.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .config import Config
from .shorts_store import media_dir

CHUNK = 1024 * 1024
MAX_BYTES = 2 * 1024 * 1024 * 1024
KEEP_FREE = 2 * 1024 * 1024 * 1024  # renders need room
VIDEO = {".mp4", ".mov", ".m4v"}
IMAGE = {".png", ".jpg", ".jpeg"}
TYPES = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime", ".png": "image/png"}
TYPES |= {".jpg": "image/jpeg", ".jpeg": "image/jpeg"}
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._()\-]{0,120}")


class MediaError(ValueError):
    pass


@dataclass(frozen=True)
class Probe:
    duration: float
    width: int
    height: int
    audio: bool

    @property
    def vertical(self) -> bool:
        return self.height > self.width


def probe(path: Path, ffmpeg: str = "ffmpeg") -> Probe:
    """Size (as displayed, so a rotated phone video reads as vertical), length and whether there's sound."""
    try:
        r = subprocess.run(
            [ffmpeg, "-hide_banner", "-nostdin", "-i", str(path)],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaError(f"couldn't run ffmpeg to read {path.name}") from exc
    info = r.stderr
    size = re.search(r"Stream #.*Video:.*?[ ,](\d{2,5})x(\d{2,5})[ ,\[]", info)
    if not size:
        raise MediaError(f"{path.name} isn't a picture or video ffmpeg can read")
    width, height = int(size[1]), int(size[2])
    turn = re.search(r"rotation of (-?\d+(?:\.\d+)?) degrees", info)
    if turn and round(abs(float(turn[1]))) % 180 == 90:
        width, height = height, width
    length = re.search(r"Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)", info)
    duration = int(length[1]) * 3600 + int(length[2]) * 60 + float(length[3]) if length else 0.0
    return Probe(duration, width, height, bool(re.search(r"Stream #.*Audio:", info)))


def clean_name(name: str) -> str:
    """A safe filename from what the browser sent."""
    name = Path(name.replace("\\", "/")).name.strip()
    name = re.sub(r"[^A-Za-z0-9 ._()\-]", "_", name).lstrip("._- ")
    if not NAME_RE.fullmatch(name) or Path(name).suffix.lower() not in VIDEO | IMAGE:
        raise MediaError("use an mp4, mov, m4v, png or jpg file")
    return name


def find(cfg: Config, name: str) -> Path | None:
    """The media file called ``name``; None if there isn't one (never anything outside the folder)."""
    if not name or not NAME_RE.fullmatch(name):
        return None
    path = media_dir(cfg) / name
    return path if path.suffix.lower() in VIDEO | IMAGE and path.is_file() else None


def listing(cfg: Config) -> list[dict]:
    try:
        files = sorted(media_dir(cfg).iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []
    out = []
    for p in files:
        if find(cfg, p.name) is None:
            continue
        st = p.stat()
        kind = "image" if p.suffix.lower() in IMAGE else "video"
        out.append({"name": p.name, "path": p, "kind": kind, "size": st.st_size, "mtime": st.st_mtime})
    return out


def receive(src: BinaryIO, length: int, dest: Path, max_bytes: int = MAX_BYTES) -> None:
    """Write ``length`` bytes from ``src`` to ``dest``, or leave nothing behind."""
    if not 0 < length <= max_bytes:
        raise MediaError(f"the file is empty or too large (limit {max_bytes // 1024**2} MB)")
    if not dest.parent.is_dir():
        raise MediaError(f"{dest.parent} doesn't exist (re-run deploy/install.sh)")
    if shutil.disk_usage(dest.parent).free - length < KEEP_FREE:
        raise MediaError("not enough free disk space")
    tmp = dest.with_name(f".{dest.name}.upload")
    try:
        with open(tmp, "wb") as out:
            left = length
            while left:
                chunk = src.read(min(CHUNK, left))
                if not chunk:
                    raise MediaError("the upload was cut off; try again")
                out.write(chunk)
                left -= len(chunk)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def add(cfg: Config, name: str, src: BinaryIO, length: int) -> str:
    name = clean_name(name)
    dest = media_dir(cfg) / name
    if dest.exists():
        raise MediaError(f"there's already a file called {name}")
    receive(src, length, dest)
    try:
        probe(dest, cfg.tools.ffmpeg)
    except MediaError:
        dest.unlink(missing_ok=True)
        raise
    return name
