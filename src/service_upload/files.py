"""The three files the uploader needs, and replacing them from the dashboard.

An upload is written next to its destination, checked, and only then moved
into place, so a wrong or half-sent file never replaces a good one. The file
it replaces is kept alongside as ``<name>.prev``.
"""

from __future__ import annotations

import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .config import Config
from .render import RenderError, probe_duration

CHUNK = 1024 * 1024
MAX_INTRO_SECONDS = 600


class UploadError(ValueError):
    pass


@dataclass(frozen=True)
class Needed:
    key: str
    label: str
    what: str
    accept: str
    max_bytes: int
    secret: bool  # written 0600: only the service account can read it
    path: Callable[[Config], Path]


NEEDED: dict[str, Needed] = {
    n.key: n
    for n in (
        Needed(
            "client_secrets",
            "client_secrets.json",
            "The OAuth client (Desktop app) downloaded from Google Cloud.",
            ".json,application/json",
            64 * 1024,
            True,
            lambda cfg: cfg.youtube.client_secrets,
        ),
        Needed(
            "token",
            "token.json",
            "The YouTube sign-in, made by service-upload-authorize on a computer with a browser.",
            ".json,application/json",
            64 * 1024,
            True,
            lambda cfg: cfg.youtube.token,
        ),
        Needed(
            "intro",
            "intro.mp4",
            "The clip put at the start of every video.",
            "video/mp4,.mp4",
            1024 * 1024 * 1024,
            False,
            lambda cfg: cfg.paths.intro_clip,
        ),
    )
}


def _json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise UploadError("that isn't a JSON file") from None
    if not isinstance(data, dict):
        raise UploadError("that isn't the right kind of JSON file")
    return data


def check_client_secrets(path: Path, cfg: Config) -> str:
    data = _json(path)
    if "refresh_token" in data:
        raise UploadError("that looks like token.json, not client_secrets.json")
    client = data.get("installed") or data.get("web")
    if not isinstance(client, dict) or not client.get("client_id") or not client.get("client_secret"):
        raise UploadError("that isn't an OAuth client file (expected the client_secrets JSON from Google Cloud)")
    return f"client {client['client_id'].split('-')[0]}…"


def check_token(path: Path, cfg: Config) -> str:
    data = _json(path)
    if "installed" in data or "web" in data:
        raise UploadError("that looks like client_secrets.json, not token.json")
    missing = [k for k in ("refresh_token", "client_id", "client_secret") if not data.get(k)]
    if missing:
        raise UploadError(f"that isn't a saved sign-in (no {', '.join(missing)}); run service-upload-authorize")
    return "sign-in with a refresh token"


def check_intro(path: Path, cfg: Config, probe: Callable[[Path, str], float] | None = None) -> str:
    try:
        seconds = (probe or probe_duration)(path, cfg.tools.ffprobe)
    except (RenderError, OSError):
        raise UploadError("ffprobe couldn't read that as a video") from None
    if not 0 < seconds <= MAX_INTRO_SECONDS:
        raise UploadError(f"that's {seconds:.0f}s long; an intro should be under {MAX_INTRO_SECONDS // 60} minutes")
    return f"{seconds:.1f}s long"


CHECKS = {"client_secrets": check_client_secrets, "token": check_token}


def status(cfg: Config) -> list[dict]:
    """What's in place: one row per needed file."""
    out = []
    for n in NEEDED.values():
        p = n.path(cfg)
        try:
            st = p.stat()
            present, size, mtime = p.is_file(), st.st_size, st.st_mtime
        except OSError:
            present, size, mtime = False, None, None
        out.append(
            {
                "key": n.key,
                "label": n.label,
                "what": n.what,
                "path": p,
                "present": present,
                "size": size,
                "mtime": mtime,
                "accept": n.accept,
                "max_bytes": n.max_bytes,
            }
        )
    return out


def save_upload(
    cfg: Config,
    key: str,
    src: BinaryIO,
    length: int,
    probe: Callable[[Path, str], float] | None = None,
) -> str:
    """Read ``length`` bytes from ``src``, check them, and put them in place. Returns a summary."""
    n = NEEDED.get(key)
    if n is None:
        raise UploadError(f"unknown file {key!r}")
    if not 0 < length <= n.max_bytes:
        raise UploadError(f"{n.label} is empty or too large (limit {n.max_bytes // 1024} KiB)")
    dest = n.path(cfg)
    if not dest.parent.is_dir():
        raise UploadError(f"{dest.parent} doesn't exist (re-run deploy/install.sh)")
    tmp = dest.with_name(f".{dest.name}.upload")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as out:
            left = length
            while left:
                chunk = src.read(min(CHUNK, left))
                if not chunk:
                    raise UploadError("the upload was cut off; try again")
                out.write(chunk)
                left -= len(chunk)
            out.flush()
            os.fsync(out.fileno())
        summary = check_intro(tmp, cfg, probe) if key == "intro" else CHECKS[key](tmp, cfg)
        os.chmod(tmp, 0o600 if n.secret else 0o644)
        if dest.is_file():
            shutil.copy2(dest, dest.with_name(dest.name + ".prev"))
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
    return summary
