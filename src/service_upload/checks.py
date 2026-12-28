"""Health checks shared by ``service-upload check`` and the dashboard's System page."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .render import LOW_SPACE, disk_usage, tool_version


@dataclass(frozen=True)
class Check:
    group: str
    label: str
    ok: bool
    detail: str


def health_checks(cfg: Config) -> list[Check]:
    out: list[Check] = []
    for name, exe in (("ffmpeg", cfg.tools.ffmpeg), ("ffprobe", cfg.tools.ffprobe)):
        version = tool_version(exe)
        out.append(Check("Tools", name, version is not None, version or f"{exe} not found on PATH"))
    p = cfg.paths
    for label, path in (("watch_dir", p.watch_dir), ("work_dir", p.work_dir)):
        out.append(Check("Folders", label, path.is_dir(), str(path)))
    try:
        free = disk_usage(p.work_dir).free
        out.append(Check("Folders", "render space", free >= LOW_SPACE, f"{free / 1024**3:.1f} GB free"))
    except OSError as exc:
        out.append(Check("Folders", "render space", False, str(exc)))
    out.append(Check("Folders", "state dir", p.state_file.parent.is_dir(), str(p.state_file.parent)))
    out.append(Check("Assets", "intro_clip", p.intro_clip.is_file(), str(p.intro_clip)))
    ref = p.preroll_reference
    if ref is not None and ref.is_file():
        out.append(Check("Assets", "preroll_reference", True, f"{ref} (fixed reference file)"))
    else:  # optional: not having one is the normal case
        where = f"{ref} not present; " if ref is not None else ""
        out.append(Check("Assets", "preroll_reference", True, f"{where}loop learned from each recording"))
    out.append(
        Check("Credentials", "client_secrets", cfg.youtube.client_secrets.is_file(), str(cfg.youtube.client_secrets))
    )
    out.append(Check("Credentials", "token", cfg.youtube.token.is_file(), str(cfg.youtube.token)))
    return out
