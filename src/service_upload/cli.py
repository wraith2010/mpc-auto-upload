"""Command-line entry point: ``service-upload``."""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__
from .config import ConfigError, default_config_path, load_config
from .render import tool_version


def _cmd_run(cfg, args) -> int:
    from .pipeline import run_once

    outcomes = run_once(cfg)
    for o in outcomes:
        logging.getLogger("service_upload").info("%s: %s %s", o.name, o.status, o.message)
    return 1 if any(o.error for o in outcomes) else 0


def _cmd_check(cfg, args) -> int:
    ok = True

    def report(label: str, good: bool, detail: str = "") -> None:
        nonlocal ok
        ok &= good
        print(f"[{'ok' if good else 'FAIL'}] {label}{': ' + detail if detail else ''}")

    for name, exe in (("ffmpeg", cfg.tools.ffmpeg), ("ffprobe", cfg.tools.ffprobe)):
        version = tool_version(exe)
        report(name, version is not None, version or f"{exe} not found on PATH")
    p = cfg.paths
    for label, path in (("watch_dir", p.watch_dir), ("work_dir", p.work_dir), ("done_dir", p.done_dir)):
        report(label, path.is_dir(), str(path))
    for label, path in (("intro_clip", p.intro_clip), ("preroll_reference", p.preroll_reference)):
        report(label, path.is_file(), str(path))
    report("state dir", p.state_file.parent.is_dir(), str(p.state_file.parent))
    report("client_secrets", cfg.youtube.client_secrets.is_file(), str(cfg.youtube.client_secrets))
    report("token", cfg.youtube.token.is_file(), str(cfg.youtube.token))
    return 0 if ok else 1


def _cmd_status(cfg, args) -> int:
    from .state import StateStore

    store = StateStore(cfg.paths.state_file)
    rows = store.items()
    if not rows:
        print("no recordings in state")
    for name, rec in rows:
        extra = rec.get("video_id") or rec.get("reason") or rec.get("last_error") or ""
        print(f"{rec.get('stage', '?'):9s} {name}  {extra}")
    return 0


def _cmd_release(cfg, args) -> int:
    from .pipeline import release

    trim = 0.0 if args.no_trim else args.trim
    release(cfg, args.name, trim)
    print(f"released {args.name} (trim {trim:.1f}s); it will be processed on the next run")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="service-upload",
        description="Trim, brand, correct and upload weekly service recordings (unlisted) to YouTube.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-c",
        "--config",
        default=None,
        help=f"config file (default: $SERVICE_UPLOAD_CONFIG or {default_config_path()})",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("run", help="process the watch folder once (what the systemd timer runs)").set_defaults(
        func=_cmd_run
    )
    sub.add_parser("check", help="verify tools, paths and credentials are in place").set_defaults(func=_cmd_check)
    sub.add_parser("status", help="list recordings and their stages").set_defaults(func=_cmd_status)

    rel = sub.add_parser("release", help="clear a hold and process a recording with a manual trim")
    rel.add_argument("name", help='recording filename, e.g. "2026-05-03 10-15-02.mp4"')
    group = rel.add_mutually_exclusive_group(required=True)
    group.add_argument("--trim", type=float, help="seconds to cut from the start")
    group.add_argument("--no-trim", action="store_true", help="keep the whole recording")
    rel.set_defaults(func=_cmd_release)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    try:
        cfg = load_config(args.config or default_config_path())
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    try:
        return args.func(cfg, args)
    except (KeyError, ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
