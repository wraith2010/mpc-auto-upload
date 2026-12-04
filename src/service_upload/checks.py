"""Health checks shared by ``service-upload check`` and the dashboard's System page."""

from __future__ import annotations

from dataclasses import dataclass

from .config import Config
from .render import tool_version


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
    for label, path in (("watch_dir", p.watch_dir), ("work_dir", p.work_dir), ("done_dir", p.done_dir)):
        out.append(Check("Folders", label, path.is_dir(), str(path)))
    out.append(Check("Folders", "state dir", p.state_file.parent.is_dir(), str(p.state_file.parent)))
    for label, path in (("intro_clip", p.intro_clip), ("preroll_reference", p.preroll_reference)):
        out.append(Check("Assets", label, path.is_file(), str(path)))
    out.append(
        Check("Credentials", "client_secrets", cfg.youtube.client_secrets.is_file(), str(cfg.youtube.client_secrets))
    )
    out.append(Check("Credentials", "token", cfg.youtube.token.is_file(), str(cfg.youtube.token)))
    return out
