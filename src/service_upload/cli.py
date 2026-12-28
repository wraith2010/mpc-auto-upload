"""Command-line entry point: ``service-upload``."""

from __future__ import annotations

import argparse
import logging
import sys

from . import __version__
from .config import ConfigError, default_config_path, load_config


def _cmd_run(cfg, args) -> int:
    from .history import History
    from .pipeline import run_once

    try:
        history = History.for_config(cfg)
    except Exception as exc:  # the dashboard's record is optional; uploading isn't
        logging.getLogger("service_upload").warning("run history unavailable: %s", exc)
        history = None
    try:
        outcomes = run_once(cfg, history=history)
    finally:
        if history is not None:
            history.close()
    for o in outcomes:
        logging.getLogger("service_upload").info("%s: %s %s", o.name, o.status, o.message)
    return 1 if any(o.error for o in outcomes) else 0


def _cmd_shorts(cfg, args) -> int:
    from .shorts import make
    from .shorts_store import Busy

    try:
        return 1 if make(cfg) else 0
    except Busy as exc:
        print(exc)
        return 0


def _cmd_publish(cfg, args) -> int:
    from .shorts import publish
    from .shorts_store import Busy

    try:
        return 1 if publish(cfg) else 0
    except Busy as exc:
        print(exc)
        return 0


def _cmd_alerts(cfg, args) -> int:
    from .alerts import check

    n = check(cfg)
    print(f"{n} new problem(s) emailed")
    return 0


def _cmd_check(cfg, args) -> int:
    from .checks import health_checks

    checks = health_checks(cfg)
    for c in checks:
        print(f"[{'ok' if c.ok else 'FAIL'}] {c.label}: {c.detail}")
    return 0 if all(c.ok for c in checks) else 1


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
    release(cfg, args.name, trim, via="command line")
    print(f"released {args.name} (trim {trim:.1f}s); it will be processed on the next run")
    return 0


def _cmd_settle(cfg, args) -> int:
    from .pipeline import parse_video_id, settle_upload

    settle_upload(cfg, args.name, None if args.not_there else parse_video_id(args.video))
    print(f"{args.name}: {'will be uploaded' if args.not_there else 'marked as uploaded'} on the next run")
    return 0


def _cmd_web(cfg, args) -> int:
    from .web import run_server

    return run_server(cfg, args.bind, args.port)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="service-upload",
        description="Trim, brand, correct and upload weekly service recordings (public) to YouTube.",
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
    sub.add_parser("shorts", help="make draft shorts from uploaded services").set_defaults(func=_cmd_shorts)
    sub.add_parser("publish", help="render edited shorts and upload the approved ones").set_defaults(func=_cmd_publish)
    sub.add_parser("alerts", help="email anything new that needs a person").set_defaults(func=_cmd_alerts)
    sub.add_parser("check", help="verify tools, paths and credentials are in place").set_defaults(func=_cmd_check)
    sub.add_parser("status", help="list recordings and their stages").set_defaults(func=_cmd_status)

    rel = sub.add_parser("release", help="clear a hold and process a recording with a manual trim")
    rel.add_argument("name", help='recording filename, e.g. "2026-05-03 10-15-02.mp4"')
    group = rel.add_mutually_exclusive_group(required=True)
    group.add_argument("--trim", type=float, help="seconds to cut from the start")
    group.add_argument("--no-trim", action="store_true", help="keep the whole recording")
    rel.set_defaults(func=_cmd_release)

    settle = sub.add_parser("settle", help="say whether an interrupted upload reached YouTube")
    settle.add_argument("name", help='recording filename, e.g. "2026-05-03 10-15-02.mp4"')
    group = settle.add_mutually_exclusive_group(required=True)
    group.add_argument("--video", help="it's there: the video's link or id")
    group.add_argument("--not-there", action="store_true", help="it isn't there: upload it")
    settle.set_defaults(func=_cmd_settle)

    web = sub.add_parser("web", help="serve the dashboard (what service-upload-web.service runs)")
    web.add_argument("--bind", help="address to listen on (default: dashboard.bind from the config)")
    web.add_argument("--port", type=int, help="port (default: dashboard.port from the config)")
    web.set_defaults(func=_cmd_web)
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
