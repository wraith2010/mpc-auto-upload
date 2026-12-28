"""Web dashboard: what's queued, what's been uploaded, every run with its log, and system health.

    service-upload web            # what service-upload-web.service runs

Standard library only, styled to match the plex-filer dashboard. Set
WEB_PASSWORD (in /etc/service-upload/env) to require a login: any user name,
that password. POSTs must come from the dashboard's own pages.

Buttons work in place: the page's script POSTs with Accept: application/json and
gets {"msg": ..., "err": ...} back; without the script, forms fall back to a
redirect with the message in the query string.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import os
import re
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

from . import __version__, limits, media, notify, shorts
from . import files as files_mod
from .checks import health_checks
from .config import Config
from .decision import FILENAME_RE, plan_recording
from .history import History
from .pipeline import (
    cancel_request,
    email_again,
    fmt_seconds,
    mark_removed,
    old_videos,
    parse_video_id,
    preroll_reference,
    queue_skipped,
    release,
    request_one,
    resumable,
    reupload,
    settle_upload,
)
from .render import disk_usage
from .shorts_store import load as load_shorts
from .shorts_store import published_times
from .state import Stage, StateStore
from .upload import make_title
from .web_common import badge, e, empty, flash, head, icon, parse_trim, rec_url, size, studio_url, when
from .web_shorts import ShortsPages

log = logging.getLogger("service_upload.web")

SERVICE, TIMER = "service-upload.service", "service-upload.timer"
DEPLOY_TIMER = "service-upload-deploy.timer"
TIMER_SECONDS = 15 * 60  # as OnCalendar in service-upload.timer
REPO_URL = "https://github.com/wraith2010/mpc-auto-upload"
# Written by deploy/install.sh next to the venv: which commit is installed.
BUILD_FILE = Path(sys.prefix).parent / "build.json"
# What auto-deploy did last, by state (see deploy/auto-deploy.sh).
DEPLOY_CLASS = {
    "up-to-date": "ok",
    "deployed": "ok",
    "waiting": "info",
    "frozen": "info",
    "busy": "info",
    "deploying": "info",
    "ci-failed": "warn",
    "blocked": "warn",
    "rolled-back": "bad",
    "broken": "bad",
    "error": "bad",
}
DEPLOY_PROBLEMS = {"rolled-back", "broken", "error"}
MAX_BODY = 16 * 1024


# ------------------------------------------------------------------ helpers
def duration(a: float | None, b: float | None) -> str:
    if not (a and b):
        return "–"
    s = int(b - a)
    if s >= 3600:
        return f"{s // 3600}h {s % 3600 // 60:02d}m"
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def iso_ts(v: str | None) -> float | None:
    if not v:
        return None
    try:
        return datetime.fromisoformat(v).timestamp()
    except ValueError:
        return None


STAGE_STYLE = {  # stage -> (label, badge class)
    "new": ("new", "info"),
    "seen": ("waiting", "info"),
    "rendered": ("rendered", "info"),
    "uploaded": ("uploaded", "ok"),
    "done": ("uploaded", "ok"),
    "held": ("held", "warn"),
    "error": ("failing", "bad"),
    "ignored": ("ignored", "muted"),
    "skipped": ("skipped", "muted"),
}
TRIM_LABEL = {"audio": "audio", "clock": "clock fallback", "manual": "manual", "none": "no trim"}
TRIM_CLASS = {"audio": "ok", "clock": "warn", "manual": "info", "none": "muted"}


def systemd_state() -> dict[str, dict[str, str]]:
    """{unit: {property: value}} for the uploader's service and timer; {} when systemd isn't there."""
    try:
        r = subprocess.run(
            [
                "systemctl",
                "show",
                SERVICE,
                TIMER,
                DEPLOY_TIMER,
                "--timestamp=unix",
                "-p",
                "Id",
                "-p",
                "ActiveState",
                "-p",
                "NextElapseUSecRealtime",
                "-p",
                "LastTriggerUSec",
                "-p",
                "ExecMainStartTimestamp",
                "-p",
                "Result",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    units: dict[str, dict[str, str]] = {}
    for block in r.stdout.strip().split("\n\n"):
        props = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if "Id" in props:
            units[props["Id"]] = props
    return units


def read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def build_info() -> dict:
    """{commit, short, subject, committed_at, installed_at}, or {} when not installed by install.sh."""
    return read_json(BUILD_FILE)


def deploy_info(cfg: Config) -> dict:
    """{status, message, checked_at, commit, target, failed_commit, deployed_at}, or {} without auto-deploy."""
    return read_json(cfg.paths.state_file.with_name("deploy.json"))


def commit_link(sha: str | None, short: str | None = None) -> str:
    if not sha:
        return "<span class=dim>–</span>"
    return f'<a href="{e(REPO_URL)}/commit/{e(sha)}" target=_blank rel=noopener><code>{e(short or sha[:7])}</code></a>'


def unix_ts(v: str | None) -> float | None:
    """A systemd time: "@1765142100", or "Mon 2026-12-07 16:15:00 EST" for the
    timer properties that some versions print that way despite --timestamp=unix."""
    if not v:
        return None
    try:
        if v.startswith("@"):
            return float(v[1:])
        m = re.search(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)(?:\.\d+)?( UTC)?", v)
        if not m:
            return None
        at = datetime.fromisoformat(m[1])
        return (at.replace(tzinfo=UTC) if m[2] else at).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


def next_run(timer: dict[str, str], running_since: float | None, now: float) -> float | None:
    """When the timer should next start a run; None if it's off. In the past when a run has
    outlasted its slot: the next one then follows as soon as it finishes."""
    if timer.get("ActiveState") != "active":
        return None
    at = unix_ts(timer.get("NextElapseUSecRealtime"))
    if at and at > now:
        return at
    # systemd gives no time while a run is going, so work it out.
    return ((running_since or now) // TIMER_SECONDS + 1) * TIMER_SECONDS


def next_service(cfg: Config, now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    s = cfg.schedule
    day = now.date() + timedelta(days=(s.service_weekday - now.weekday()) % 7)
    at = datetime.combine(day, s.service_time)
    return at if at > now else at + timedelta(days=7)


def folder_usage(path: Path) -> tuple[int, int]:
    """(files, bytes) directly inside ``path``."""
    n = total = 0
    try:
        for p in path.iterdir():
            if p.is_file():
                n += 1
                total += p.stat().st_size
    except OSError:
        pass
    return n, total


# --------------------------------------------------------------- recordings
def recordings(cfg: Config, store: StateStore, now: float | None = None) -> list[dict]:
    """Every recording the uploader knows about or can see, with what's happening to it.

    Merges state.json with the watch folder, so files the next run will pick up
    (and files it will ignore) show too.
    """
    now = time.time() if now is None else now
    min_age = cfg.watch.min_age_minutes * 60
    full = not limits.uploads_left(cfg, store, now)
    rows: dict[str, dict] = {}
    for name, rec in store.items():
        rows[name] = {"name": name, "rec": rec, "stage": rec.get("stage", "seen")}

    watch = cfg.paths.watch_dir
    try:
        files = sorted(p for p in watch.iterdir() if p.is_file()) if watch.is_dir() else []
    except OSError:
        files = []
    for p in files:
        try:
            st = p.stat()
        except OSError:
            continue
        row = rows.setdefault(p.name, {"name": p.name, "rec": {}, "stage": "new"})
        row["file"] = {"size": st.st_size, "mtime": st.st_mtime}
        if plan_recording(p.name, cfg.schedule) is None:
            row["stage"] = "ignored"

    out = []
    for row in rows.values():
        rec, stage, f = row["rec"], row["stage"], row.get("file")
        m = FILENAME_RE.match(row["name"])
        try:
            row["recorded"] = datetime(*(int(g) for g in m.groups())).timestamp() if m else None
        except ValueError:
            row["recorded"] = None
        row["size"] = (f or {}).get("size") or rec.get("size")
        failing = bool(rec.get("last_error")) and stage not in ("held", "done")
        row["display"] = "error" if failing else stage
        row["attention"] = stage == "held" or failing
        row["note"] = _note(cfg, row, now, min_age)
        ready = row["note"].endswith(" on the next run.") or "renders on the next run" in row["note"]
        if full and ready and stage in ("seen", "rendered"):
            row["note"] = "Ready, but today's upload limit is used up: continues after midnight."
        row["active"] = stage in ("new", "seen", "rendered", "uploaded")
        out.append(row)

    def key(r):
        group = 0 if r["attention"] else 1 if r["active"] else 3 if r["stage"] == "ignored" else 2
        # Waiting ones oldest first, the order runs take them in; the rest newest first.
        t = r["recorded"] or 0
        return (group, t if group == 1 else -t, r["name"])

    return sorted(out, key=key)


def _note(cfg: Config, row: dict, now: float, min_age: float) -> str:
    rec, stage, f = row["rec"], row["stage"], row.get("file")
    if stage == "ignored":
        return "Not a recording name (YYYY-MM-DD HH-MM-SS.mp4): left alone."
    if stage == "held":
        return e(rec.get("reason") or "held for review")
    if stage == "skipped":
        return "Already old when first seen, so not uploaded. Queue it, process it now, or release it with your own cut point."

    if rec.get("offline_since") and stage != "done":
        return f"Couldn't reach YouTube since {when(rec['offline_since'])}; tried again on every run: {e(rec['last_error'])}"
    if rec.get("last_error") and stage != "done":
        tries = f"attempt {rec.get('attempts', 1)} of {cfg.watch.max_attempts}"
        return f"Failed ({e(tries)}), retried next run: {e(rec['last_error'])}"
    if stage == "new":
        return "Seen for the first time on the next run."
    if stage == "seen":
        if f is None:
            return "File has left the watch folder."
        if f["size"] != rec.get("size"):
            return "Still growing since the last check: OBS may still be recording."
        ready_at = f["mtime"] + min_age
        if ready_at > now:
            return f"Too new: ready {when(ready_at)}."
        if rec.get("replaced"):
            return "Re-upload: renders on the next run with the new trim."
        if rec.get("release"):
            return "Released: renders on the next run with a manual trim."
        return "Stable: renders on the next run."
    if stage == "rendered":
        return "Rendered; uploads on the next run."
    if stage == "uploaded":
        return "On YouTube; cleanup finishes on the next run."
    if stage == "done":
        return e(rec.get("title") or "")
    return ""


def trim_cell(rec: dict) -> str:
    if "trim_seconds" not in rec:
        return '<span class="dim">–</span>'
    src = rec.get("trim_source", "none")
    t = "" if src == "none" else f"<b>{fmt_seconds(rec['trim_seconds'])}</b> "
    return f"{t}{badge(src, TRIM_CLASS.get(src), TRIM_LABEL.get(src, src))}"


def video_cell(rec: dict) -> str:
    vid = rec.get("video_id")
    if not vid:
        return '<span class="dim">–</span>'
    return f'<a href="{e(studio_url(vid))}" target=_blank rel=noopener>{e(vid)}</a>'


# ------------------------------------------------------------------- layout
# Same tile as plex-filer's (violet-to-pink rounded square), with an upload arrow.
FAVICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    '<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">'
    '<stop offset="0" stop-color="#7b6cff"/><stop offset="1" stop-color="#c56bff"/></linearGradient></defs>'
    '<rect width="32" height="32" rx="8" fill="url(#g)"/>'
    '<path d="M16 21V10M11.5 14.5 16 10l4.5 4.5M10 23.5h12" fill="none" stroke="#fff" stroke-width="2.6" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>'
)

CSS = """
:root{color-scheme:light dark;
--bg:#f4f5f9;--surface:#fff;--surface2:#f0f2f7;--line:#e2e5ee;--line2:#d5d9e4;--text:#151821;--muted:#677089;--dim:#9aa1b4;
--accent:#6a5cff;--accent2:#8a7dff;--accent-ink:#fff;--ok:#119a62;--warn:#c27a06;--bad:#df3f3a;--info:#2f78e6;
--shadow:0 1px 2px rgba(16,24,40,.05),0 4px 16px rgba(16,24,40,.05);--radius:14px}
@media (prefers-color-scheme:dark){:root{
--bg:#0c0e13;--surface:#14171f;--surface2:#1a1e28;--line:#232836;--line2:#2e3445;--text:#e8eaf0;--muted:#8d95aa;--dim:#5d6579;
--accent:#8b7cff;--accent2:#a99dff;--accent-ink:#fff;--ok:#3ecf8e;--warn:#f3b04a;--bad:#ff6b6b;--info:#62a6ff;
--shadow:0 1px 2px rgba(0,0,0,.3),0 8px 24px rgba(0,0,0,.25)}}
*{box-sizing:border-box}
html,body{margin:0}
body{font:14px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--text);
-webkit-font-smoothing:antialiased;font-feature-settings:"tnum" 1,"cv11" 1}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.ic{width:18px;height:18px;flex:none}
code{font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;background:var(--surface2);
padding:1px 5px;border-radius:5px;border:1px solid var(--line)}

/* shell */
.app{display:grid;grid-template-columns:236px 1fr;min-height:100vh}
.side{position:sticky;top:0;height:100vh;display:flex;flex-direction:column;gap:6px;padding:18px 14px;
background:var(--surface);border-right:1px solid var(--line)}
.brand{display:flex;align-items:center;gap:10px;padding:4px 8px 16px;color:var(--text);font-weight:650;font-size:15px;letter-spacing:-.01em}
.brand:hover{text-decoration:none}
.logo{width:30px;height:30px;border-radius:9px;display:grid;place-items:center;color:#fff;
background:linear-gradient(135deg,var(--accent),#c56bff);box-shadow:0 4px 14px color-mix(in srgb,var(--accent) 40%,transparent)}
.logo .ic{width:15px;height:15px}
.nav{display:flex;flex-direction:column;gap:2px}
.nav a{display:flex;align-items:center;gap:11px;padding:8px 10px;border-radius:9px;color:var(--muted);font-weight:500}
.nav a:hover{background:var(--surface2);color:var(--text);text-decoration:none}
.nav a.on{background:color-mix(in srgb,var(--accent) 13%,transparent);color:var(--text)}
.nav a.on .ic{color:var(--accent)}
.nav .count{margin-left:auto;min-width:22px;padding:0 7px;border-radius:20px;font-size:12px;font-weight:600;text-align:center;
background:color-mix(in srgb,var(--warn) 18%,transparent);color:var(--warn)}
.nav .count:empty,.nav .count[data-n="0"]{display:none}
.side-foot{margin-top:auto;display:flex;flex-direction:column;gap:10px}
.status{display:flex;gap:11px;align-items:flex-start;padding:12px;border-radius:12px;background:var(--surface2);border:1px solid var(--line)}
.status .dot{width:9px;height:9px;border-radius:50%;margin-top:6px;background:var(--dim);flex:none;position:relative}
.status[data-state=idle] .dot{background:var(--ok)}
.status[data-state=off] .dot{background:var(--warn)}
.status[data-state=running] .dot,.status[data-state=starting] .dot{background:var(--info)}
.status[data-state=running] .dot::after,.status[data-state=starting] .dot::after{content:"";position:absolute;inset:-4px;border-radius:50%;
border:2px solid var(--info);animation:ping 1.4s cubic-bezier(0,0,.2,1) infinite}
@keyframes ping{75%,100%{transform:scale(1.9);opacity:0}}
.status .t{font-weight:600}.status .s{color:var(--muted);font-size:12.5px}
.build{color:var(--dim);font-size:12px;padding:0 4px}
.main{min-width:0}
main{padding:30px 36px 60px;max-width:1240px}

/* progress bar */
.progress{position:fixed;top:0;left:0;right:0;height:2px;z-index:50;overflow:hidden;opacity:0;transition:opacity .2s}
.progress.on{opacity:1}
.progress::before{content:"";position:absolute;inset:0;width:40%;background:linear-gradient(90deg,transparent,var(--accent),transparent);
animation:slide 1.1s ease-in-out infinite}
@keyframes slide{from{transform:translateX(-100%)}to{transform:translateX(260%)}}

/* page head */
.head{display:flex;align-items:flex-end;justify-content:space-between;gap:16px;margin-bottom:22px;flex-wrap:wrap}
h1{font-size:24px;line-height:1.2;letter-spacing:-.02em;margin:0;font-weight:680;word-break:break-word}
.sub{color:var(--muted);margin:4px 0 0}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--muted);font-weight:600;margin:34px 0 12px}

/* stat cards */
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(165px,1fr));gap:14px}
.stat{position:relative;display:block;background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);
padding:16px 18px;box-shadow:var(--shadow);color:var(--text);transition:border-color .15s,transform .15s;min-width:0}
a.stat:hover{text-decoration:none;border-color:var(--line2);transform:translateY(-1px)}
.stat .k{color:var(--muted);font-size:12.5px;font-weight:500}
.stat .v{font-size:28px;font-weight:680;letter-spacing:-.02em;margin-top:6px;line-height:1.15}
.stat .v.sm{font-size:20px;padding-top:5px}
.stat .s{color:var(--muted);font-size:12.5px;margin-top:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.stat .ic{position:absolute;right:16px;top:16px;color:var(--dim)}
.stat.warn{border-color:color-mix(in srgb,var(--warn) 45%,var(--line))}.stat.warn .v,.stat.warn .ic{color:var(--warn)}
.stat.bad{border-color:color-mix(in srgb,var(--bad) 45%,var(--line))}.stat.bad .v,.stat.bad .ic{color:var(--bad)}
.stat.ok .ic{color:var(--ok)}

/* panels & tables */
.panel{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);overflow:hidden}
.panel.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:11px 16px;vertical-align:top}
th{font-size:12px;color:var(--muted);font-weight:500;border-bottom:1px solid var(--line);background:var(--surface);white-space:nowrap}
td{border-bottom:1px solid var(--line)}
tr:last-child td{border-bottom:0}
tbody tr{transition:background .12s}tbody tr:hover{background:var(--surface2)}
td.num,th.num{text-align:right;white-space:nowrap}
td.when{white-space:nowrap;color:var(--muted)}
td.when a{color:inherit}
td.nowrap{white-space:nowrap}td .acts{display:flex;gap:8px;align-items:center;justify-content:flex-end}td .acts form{margin:0}
tr.ignored td{opacity:.6}
.zero{color:var(--dim)}
.path{font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;word-break:break-all}
.dim{color:var(--dim)}.muted{color:var(--muted)}
.limit{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px 20px;padding:14px 18px;margin-bottom:16px}
.limit .acts{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.limit form{margin:0}
.limit .group input{width:76px}.limit .s{color:var(--muted);font-size:13px}
.files{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}
.fc{display:flex;flex-direction:column;gap:6px;background:var(--surface);border:1px solid var(--line);
border-radius:var(--radius);box-shadow:var(--shadow);padding:16px 18px}
.fc.missing{border-color:color-mix(in srgb,var(--bad) 45%,var(--line))}
.fc-top{display:flex;align-items:center;justify-content:space-between;gap:10px}
.fc-top b{font-size:15px}
.fc .what{color:var(--muted);font-size:13px}
.fc .path{color:var(--dim);font-size:11.5px}
.fc-foot{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:auto;padding-top:10px;
border-top:1px solid var(--line)}
.fc-foot .meta{color:var(--muted);font-size:12.5px;white-space:nowrap}
.fc form{margin:0}
.files.shorts{grid-template-columns:repeat(auto-fill,minmax(300px,1fr));align-items:start}
.short video,.short img{width:100%;height:420px;object-fit:contain;background:#000;border-radius:9px}
.short .fc-top .meta{color:var(--muted);font-size:12.5px;word-break:break-word}
.short form{display:flex;flex-direction:column;gap:8px}.short .acts{display:flex;flex-wrap:wrap;gap:8px}
.short .alert{margin:0}.short summary{cursor:pointer;color:var(--muted);font-size:13px;margin-bottom:8px}
.trim{display:grid;grid-template-columns:1fr 1fr;gap:8px}.trim label{display:flex;flex-direction:column;color:var(--muted);font-size:12.5px}
.fc label.btn,label.btn.pick{cursor:pointer;position:relative}
label.btn.pick.busy{pointer-events:none;opacity:.75}
.fc label.btn input,label.btn.pick input{position:absolute;inset:0;width:100%;height:100%;opacity:0;cursor:pointer;font-size:0}
.fc label.btn:focus-within{box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}
.fc label.btn.busy{pointer-events:none;opacity:.75}
.note{color:var(--muted);font-size:13px;margin-top:2px}
.form{display:grid;grid-template-columns:max-content minmax(0,1fr);gap:12px 18px;align-items:start;padding:18px}
.form>label{padding-top:7px;color:var(--muted)}
.form input:not([type=checkbox]),.form textarea,.form select{width:100%;max-width:560px}
.form .hint{color:var(--dim);font-size:12.5px;margin-top:4px;max-width:560px}
.form .full{grid-column:1/-1}
.form .acts{grid-column:2;display:flex;flex-wrap:wrap;gap:8px}
.form .sep{grid-column:1/-1;border-top:1px solid var(--line);margin:4px 0}
.check{display:flex;gap:9px;align-items:center;font-weight:550}
.check input{width:16px;height:16px;accent-color:var(--accent)}
.row2{display:flex;gap:10px;max-width:560px}.row2>*{flex:1;min-width:0}
.fname{font-weight:600;word-break:break-all}
a.fname{color:var(--text)}

/* badges */
.badge{display:inline-flex;align-items:center;gap:6px;padding:2px 9px;border-radius:20px;font-size:12px;font-weight:550;white-space:nowrap;
color:var(--muted);background:color-mix(in srgb,currentColor 13%,transparent)}
.badge::before{content:"";width:6px;height:6px;border-radius:50%;background:currentColor}
.badge.ok{color:var(--ok)}.badge.warn{color:var(--warn)}.badge.bad{color:var(--bad)}.badge.info{color:var(--info)}
.chip{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--muted);padding:2px 8px;border-radius:7px;background:var(--surface2);border:1px solid var(--line)}
.chip .ic{width:13px;height:13px}

/* buttons & inputs */
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;font:inherit;font-weight:550;font-size:13.5px;
height:34px;padding:0 14px;border-radius:9px;border:1px solid var(--line2);background:var(--surface);color:var(--text);cursor:pointer;
transition:background .15s,border-color .15s,box-shadow .15s,transform .05s,opacity .15s;white-space:nowrap}
button:hover{background:var(--surface2)}
button:active{transform:translateY(1px)}
button:focus-visible,input:focus-visible,summary:focus-visible{outline:none;box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}
button .ic{width:15px;height:15px}
button.primary{background:var(--accent);border-color:var(--accent);color:var(--accent-ink);
box-shadow:0 2px 10px color-mix(in srgb,var(--accent) 35%,transparent)}
button.primary:hover{background:var(--accent2);border-color:var(--accent2)}
button.ghost{border-color:transparent;background:transparent;color:var(--muted)}
button.ghost:hover{background:var(--surface2);color:var(--text)}
button.armed{background:var(--warn);border-color:var(--warn);color:#fff}
button.block{width:100%}
button:disabled{opacity:.55;cursor:default;transform:none}
.spin{width:14px;height:14px;border-radius:50%;border:2px solid currentColor;border-right-color:transparent;animation:rot .7s linear infinite;flex:none}
@keyframes rot{to{transform:rotate(360deg)}}
input{font:inherit;font-size:13.5px;height:34px;padding:0 11px;border-radius:9px;border:1px solid var(--line2);background:var(--surface);color:var(--text);
transition:border-color .15s,box-shadow .15s}
textarea,select{font:inherit;font-size:13.5px;padding:7px 11px;border-radius:9px;border:1px solid var(--line2);background:var(--surface);
color:var(--text);transition:border-color .15s,box-shadow .15s}
select{height:34px;padding:0 11px}
textarea{resize:vertical;line-height:1.5}
input::placeholder,textarea::placeholder{color:var(--dim)}
input:focus,textarea:focus,select:focus{border-color:var(--accent)}
textarea:focus-visible,select:focus-visible{outline:none;box-shadow:0 0 0 3px color-mix(in srgb,var(--accent) 35%,transparent)}
.group{display:inline-flex}
.group input{border-top-right-radius:0;border-bottom-right-radius:0;border-right:0;width:120px}
.group button{border-top-left-radius:0;border-bottom-left-radius:0}

/* attention cards */
.rv{background:var(--surface);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);margin-bottom:16px;
overflow:hidden;transition:opacity .3s,transform .3s,max-height .35s ease,margin .35s ease,border-color .2s}
.rv.busy{border-color:color-mix(in srgb,var(--accent) 50%,var(--line))}
.rv.gone{opacity:0;transform:translateX(24px) scale(.98);max-height:0!important;margin-bottom:0;border-width:0}
.rv-head{padding:16px 20px 0;display:flex;gap:14px;align-items:flex-start}
.rv-ic{width:38px;height:38px;border-radius:10px;display:grid;place-items:center;background:var(--surface2);color:var(--muted);flex:none}
.rv-ic.warn{color:var(--warn);background:color-mix(in srgb,var(--warn) 12%,transparent)}
.rv-ic.bad{color:var(--bad);background:color-mix(in srgb,var(--bad) 12%,transparent)}
.rv-title{min-width:0;flex:1}
.meta{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-top:6px;color:var(--muted);font-size:12.5px}
.rv-body{padding:12px 20px 4px 72px}
.problem{color:var(--text);margin:0 0 10px}
.rv-actions{display:flex;flex-wrap:wrap;gap:8px;padding:10px 20px 16px 72px;align-items:center}
.rv-actions form{margin:0}
.rv-actions .lbl{color:var(--muted);font-size:12.5px}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px}
.fact{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:12px 14px;min-width:0;box-shadow:var(--shadow)}
.fact .k{font-size:11.5px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:600;margin-bottom:5px}
.fact .v{display:flex;align-items:center;gap:8px;flex-wrap:wrap;word-break:break-word}
.fact .n{color:var(--muted);font-size:12.5px;margin-top:4px;word-break:break-word}
pre{background:var(--surface2);border:1px solid var(--line);border-radius:9px;padding:9px 12px;overflow-x:auto;font-size:12.5px;margin:4px 0 12px;
font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace}
.cmd-label{color:var(--muted);font-size:12.5px}

/* bars */
.bar{height:8px;border-radius:8px;background:var(--line2);overflow:hidden;margin-top:10px}
.bar span{display:block;height:100%;border-radius:8px;background:var(--accent)}
.bar.warn span{background:var(--warn)}.bar.bad span{background:var(--bad)}
.dots{display:flex;gap:5px;margin-top:10px}
.dots i{width:12px;height:12px;border-radius:4px;background:var(--line2)}
.dots i.ok{background:var(--ok)}.dots i.warn{background:var(--warn)}.dots i.info{background:var(--info)}.dots i.muted{background:var(--dim)}

/* misc */
.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.seg{display:inline-flex;background:var(--surface2);border:1px solid var(--line);border-radius:10px;padding:3px;flex-wrap:wrap}
.seg a{padding:5px 12px;border-radius:7px;color:var(--muted);font-weight:500;font-size:13px}
.seg a.on{background:var(--surface);color:var(--text);box-shadow:var(--shadow)}
.seg a:hover{text-decoration:none;color:var(--text)}
.seg a .n{color:var(--dim);margin-left:4px}
.empty{display:flex;flex-direction:column;align-items:center;gap:8px;color:var(--muted);padding:44px 20px;text-align:center;
background:var(--surface);border:1px dashed var(--line2);border-radius:var(--radius)}
.empty .ic{width:28px;height:28px;color:var(--ok)}
.empty.small{padding:22px}
.alert{display:flex;gap:10px;align-items:flex-start;padding:12px 14px;border-radius:11px;margin-bottom:18px;
background:color-mix(in srgb,var(--bad) 10%,transparent);border:1px solid color-mix(in srgb,var(--bad) 35%,transparent);color:var(--text)}
.alert.warn{background:color-mix(in srgb,var(--warn) 10%,transparent);border-color:color-mix(in srgb,var(--warn) 35%,transparent)}
.alert .ic{color:var(--bad);margin-top:1px}.alert.warn .ic{color:var(--warn)}
.errors li{margin:4px 0}
.log{font-family:ui-monospace,"SF Mono",SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;line-height:1.65;
background:#0b0d12;color:#cfd5e2;border-radius:var(--radius);padding:14px 0;overflow-x:auto;border:1px solid var(--line)}
.log div{padding:0 16px;white-space:pre-wrap;word-break:break-all}
.log div:hover{background:rgba(255,255,255,.04)}
.log .t{color:#5d6579}.log .lv{display:inline-block;width:68px;color:#7f8aa3}
.log a.r{color:#7f8aa3;display:inline-block;width:62px}
.log .WARNING .lv,.log .WARNING{color:#f3b04a}.log .ERROR .lv,.log .ERROR,.log .CRITICAL{color:#ff7b7b}
.pager{margin-top:14px}
.kv{display:grid;grid-template-columns:max-content 1fr;gap:6px 18px}
.kv dt{color:var(--muted)}.kv dd{margin:0;word-break:break-word}

/* toasts */
#toasts{position:fixed;right:20px;bottom:20px;display:flex;flex-direction:column;gap:10px;z-index:60;width:min(400px,calc(100vw - 40px))}
.toast{display:flex;gap:11px;align-items:flex-start;padding:12px 14px;border-radius:12px;background:var(--surface);color:var(--text);
border:1px solid var(--line2);box-shadow:0 10px 30px rgba(0,0,0,.18);animation:tin .25s ease-out;transition:opacity .25s,transform .25s}
.toast.out{opacity:0;transform:translateY(8px)}
@keyframes tin{from{opacity:0;transform:translateY(10px)}}
.toast .ic{margin-top:1px}
.toast.ok .ic{color:var(--ok)}.toast.bad .ic{color:var(--bad)}.toast.info .ic{color:var(--info)}
.toast .body{flex:1;min-width:0;word-break:break-word}
.toast .acts{display:flex;gap:12px;margin-top:6px;font-weight:550}
.toast .x{background:none;border:0;height:auto;padding:0 2px;color:var(--dim);font-size:18px;line-height:1}
.toast .x:hover{color:var(--text);background:none}

@media (max-width:860px){
.app{grid-template-columns:1fr}
.side{position:sticky;height:auto;flex-direction:row;align-items:center;flex-wrap:wrap;padding:10px 14px;z-index:20;border-right:0;border-bottom:1px solid var(--line)}
.brand{padding:0 6px 0 0}.brand span:last-child{display:none}
.nav{flex-direction:row;overflow-x:auto}.nav a{padding:6px 9px}.nav a span.l{display:none}
.side-foot{margin:0 0 0 auto;flex-direction:row;align-items:center}
.status{padding:6px 10px}.status .s,.build{display:none}
main{padding:22px 16px 50px}
.rv-body,.rv-actions{padding-left:20px}
.rv-ic{display:none}
.form{grid-template-columns:1fr;gap:6px}.form>label{padding-top:8px}.form .acts{grid-column:1;margin-top:8px}
}
"""

JS = r"""
const $=(s,r=document)=>r.querySelector(s),$$=(s,r=document)=>[...r.querySelectorAll(s)];
const IC={ok:'<path d="M20 6 9 17l-5-5"/>',bad:'<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>',
 info:'<circle cx="12" cy="12" r="9"/><path d="M12 8h.01M11 12h1v4h1"/>'};
const svg=p=>`<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${p}</svg>`;
const esc=s=>String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function rel(ts){const d=Date.now()/1000-ts,a=Math.abs(d);
 if(a<45)return d<0?'in a moment':'just now';
 const s=a<3600?Math.round(a/60)+' min':a<86400?Math.round(a/3600)+' h':Math.round(a/86400)+' d';
 return d<0?'in '+s:s+' ago';}
function stamps(){for(const t of $$('time[data-ts]')){const ts=+t.dataset.ts,d=new Date(ts*1000);
 t.title=d.toLocaleString();t.textContent=Math.abs(Date.now()/1000-ts)<172800?rel(ts):d.toLocaleString([],{dateStyle:'medium',timeStyle:'short'});}}
stamps();setInterval(stamps,30000);

function toast(kind,text,acts=[],ms){const el=document.createElement('div');el.className='toast '+kind;
 el.innerHTML=svg(IC[kind]||IC.info)+`<div class="body"><div>${esc(text)}</div>${acts.length?'<div class="acts"></div>':''}</div><button class="x" aria-label="Dismiss">×</button>`;
 for(const a of acts){const l=document.createElement('a');l.textContent=a.label;l.href=a.href||'#';
  if(a.fn)l.onclick=ev=>{ev.preventDefault();a.fn();};$('.acts',el).append(l);}
 const close=()=>{el.classList.add('out');setTimeout(()=>el.remove(),260);};
 $('.x',el).onclick=close;$('#toasts').append(el);
 if(ms!==0)setTimeout(close,ms||(kind==='bad'?12000:6000));return el;}
for(const f of $$('[data-flash]')){toast(f.dataset.flash,f.textContent);f.remove();}
if(location.search.match(/[?&](msg|err)=/)){const u=new URL(location);u.searchParams.delete('msg');u.searchParams.delete('err');history.replaceState(null,'',u);}

let busy=0;function progress(on){busy+=on?1:-1;$('#progress').classList.toggle('on',busy>0);}
function setCount(n){for(const c of $$('[data-attention-count]')){c.textContent=n;c.dataset.n=n;}}

// --- buttons that work in place
document.addEventListener('submit',async ev=>{
 const f=ev.target;if(!f.matches('form[data-async]'))return;
 ev.preventDefault();
 const btn=ev.submitter||$('button',f);
 const ask=btn.dataset.confirm||f.dataset.confirm;
 if(ask&&!btn.classList.contains('armed')){
  btn.classList.add('armed');btn.dataset.label=btn.innerHTML;btn.innerHTML=esc(ask);
  clearTimeout(btn._t);btn._t=setTimeout(()=>{btn.classList.remove('armed');btn.innerHTML=btn.dataset.label;},4000);return;}
 clearTimeout(btn._t);
 const scope=f.closest('[data-item]')||f;
 const btns=$$('button',scope);btns.forEach(b=>b.disabled=true);scope.classList.add('busy');
 const label=btn.dataset.label||btn.innerHTML;btn.innerHTML=`<span class="spin"></span>${esc(f.dataset.busy||'Working…')}`;
 progress(true);
 if(f.dataset.kind==='run'){runBase=state.last?state.last.id:0;setStatus({...state,starting:true});}
 const body=new URLSearchParams(new FormData(f));if(btn.name)body.set(btn.name,btn.value);
 let r;
 try{const res=await fetch(f.getAttribute('action'),{method:'POST',body,headers:{'Accept':'application/json'}});
  r=(res.headers.get('Content-Type')||'').includes('json')?await res.json()
   :{err:res.status===401?'Your login expired: reload the page.':`The dashboard answered ${res.status}: ${(await res.text()).slice(0,200)}`};}
 catch(e){r={err:'Could not reach the dashboard: '+e.message};}
 progress(false);
 btn.classList.remove('armed');
 if(r.err){toast('bad',r.err);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);scope.classList.remove('busy');
  if(f.dataset.kind==='run'){runBase=null;setStatus({...state,starting:false});}return;}
 if(scope.matches('[data-item]')){toast('ok',r.msg);removeItem(scope);}
 else if(f.dataset.kind==='run'){toast('info',r.msg);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);scope.classList.remove('busy');
  fast=40;clearTimeout(timer);timer=setTimeout(poll,1500);}
 else if(f.dataset.reload!==undefined){toast('ok',r.msg);setTimeout(()=>location.reload(),900);}
 else{toast('ok',r.msg);btn.innerHTML=label;btns.forEach(b=>b.disabled=false);}
});

// --- uploading the files the uploader needs
document.addEventListener('submit',ev=>{if(ev.target.matches('form[data-upload]'))ev.preventDefault();});
document.addEventListener('change',ev=>{
 const inp=ev.target,f=inp.closest&&inp.closest('form[data-upload]');if(!f)return;
 const file=inp.files[0];if(!file)return;
 const lbl=$('label',f),t=$('.t',lbl),label=t.innerHTML,reset=()=>{inp.value='';};
 if(file.size>+f.dataset.max){toast('bad',`${file.name} is too large for ${f.dataset.label}.`);reset();return;}
 lbl.classList.add('busy');inp.disabled=true;t.innerHTML='<span class="spin"></span>Uploading…';progress(true);
 const done=r=>{progress(false);lbl.classList.remove('busy');inp.disabled=false;t.innerHTML=label;reset();
  if(r.err){toast('bad',r.err);return;}toast('ok',r.msg);setTimeout(()=>location.reload(),1200);};
 const x=new XMLHttpRequest();x.open('POST',f.getAttribute('action')+(f.dataset.named!==undefined?'?name='+encodeURIComponent(file.name):''));
 x.setRequestHeader('Accept','application/json');x.setRequestHeader('Content-Type','application/octet-stream');
 x.upload.onprogress=e=>{if(e.lengthComputable)t.innerHTML=`<span class="spin"></span>${Math.round(e.loaded/e.total*100)}%`;};
 x.onload=()=>{let r;try{r=JSON.parse(x.responseText);}catch(e){r={err:x.status===401?'Your login expired: reload the page.':`The dashboard answered ${x.status}: ${x.responseText.slice(0,200)}`};}done(r);};
 x.onerror=()=>done({err:'The upload failed: the connection was closed.'});
 x.send(file);
});

function removeItem(el){el.style.maxHeight=el.scrollHeight+'px';requestAnimationFrame(()=>{el.classList.add('gone');});
 setTimeout(()=>{el.remove();const left=$$('[data-item]').length;setCount(state.attention=Math.max(0,state.attention-1));
  if(!left&&$('#attention'))$('#attention').innerHTML='<div class="empty small">'+svg(IC.ok)+'<div><b>All clear.</b> Nothing needs you.</div></div>';},380);}

// --- live uploader status
let state=JSON.parse($('#status-data').textContent),timer,fast=0,runBase=null;
function nextRun(s){const due=s.next-Date.now()/1000;
 return due<=0&&s.running?'next run when this one finishes':'next run '+(due<45?'any moment':rel(s.next));}
function setStatus(s){state=s;const el=$('#status');let st,t,sub;
 if(s.running){st='running';t='Working now';sub=(s.started?'started '+rel(s.started):'in progress')+(s.next?' · '+nextRun(s):'');}
 else if(s.starting){st='starting';t='Starting…';sub='waiting for the run to begin';}
 else if(s.timer&&s.timer!=='active'){st='off';t='Timer off';sub='no next run: start one by hand';}
 else{st='idle';t='Idle';sub=s.next?nextRun(s):(s.systemd?'no run scheduled':'timer status unavailable');}
 el.dataset.state=st;$('.t',el).textContent=t;$('.s',el).textContent=sub;setCount(s.attention);}
async function poll(){let n;try{n=await (await fetch('/api/status',{headers:{'Accept':'application/json'}})).json();}catch(e){}
 if(n){
  if(!state.running&&n.running&&!state.starting)toast('info','A run has started.');
  if(n.last&&n.last.finished&&!n.running&&(state.running||(runBase!==null&&n.last.id>runBase))){
   const st=n.last.stats||{},parts=[];
   if(st.uploaded)parts.push(st.uploaded+' uploaded');if(st.rendered)parts.push(st.rendered+' rendered');
   if(st.new)parts.push(st.new+' new');if(st.held)parts.push(st.held+' held');
   if(n.last.errors)parts.push(n.last.errors+' error'+(n.last.errors>1?'s':''));
   if(st['email failed'])parts.push('email not sent');
   toast(n.last.errors||st['email failed']?'bad':'ok','Run finished: '+(parts.join(' · ')||'nothing new'),
    [{label:'View run',href:'/runs/'+n.last.id},{label:'Reload page',fn:()=>location.reload()}],0);
   runBase=null;fast=0;}
  let starting=runBase!==null&&!n.running;
  if(starting&&fast<=1){toast('bad','The run did not start. Check journalctl -u service-upload.');runBase=null;starting=false;}
  setStatus({...n,starting});}
 fast=Math.max(0,fast-1);
 timer=setTimeout(poll,(state.running||state.starting||fast)?2500:20000);}
setStatus(state);timer=setTimeout(poll,20000);

// --- logs that keep themselves up to date (#live[data-live]: the Logs page, and a run in progress)
let liveLast=null,liveBusy=false;
async function refreshLive(){const el=$('#live[data-live]');if(!el||document.hidden||liveBusy)return;
 const picking=()=>{const x=getSelection();return x&&!x.isCollapsed&&el.contains(x.anchorNode);};
 if(picking())return; // don't wipe out text being copied
 liveBusy=true;
 try{const res=await fetch(location.href,{cache:'no-store'});if(!res.ok)return;
  const n=new DOMParser().parseFromString(await res.text(),'text/html').querySelector('#live');
  if(!n||picking()||n.outerHTML===liveLast)return;
  liveLast=n.outerHTML;
  const d=document.documentElement,follow=d.scrollHeight>innerHeight&&innerHeight+scrollY>=d.scrollHeight-60;
  el.replaceWith(document.adoptNode(n));stamps();
  if(follow)scrollTo(0,d.scrollHeight);
 }catch(e){}finally{liveBusy=false;}}
if($('#live[data-live]')){setInterval(refreshLive,5000);document.addEventListener('visibilitychange',refreshLive);}
"""


def stat(k: str, v, s: str = "", href: str | None = None, ic: str = "", cls: str = "", small: bool = False) -> str:
    tag, attr = ("a", f' href="{e(href)}"') if href else ("div", "")
    vcls = "v sm" if small else "v"
    return (
        f'<{tag} class="stat {cls}"{attr}>{icon(ic) if ic else ""}<div class=k>{k}</div>'
        f"<div class='{vcls}'>{v}</div><div class=s>{s}</div></{tag}>"
    )


# ---------------------------------------------------------------- the app
class App(ShortsPages):
    def __init__(self, cfg: Config, password: str | None = None):
        self.cfg = cfg
        self.password = password

    @contextmanager
    def history(self) -> Iterator[History]:
        h = History.for_config(self.cfg)
        try:
            yield h
        finally:
            h.close()

    def store(self) -> StateStore:
        return StateStore(self.cfg.paths.state_file)

    # --------------------------------------------------------------- status
    def status(self, units: dict | None = None, rows: list[dict] | None = None) -> dict:
        """What the sidebar shows; also served as /api/status for the page to poll."""
        units = systemd_state() if units is None else units
        svc, tmr = units.get(SERVICE, {}), units.get(TIMER, {})
        with self.history() as h:
            last = h.last_run()
        if units:
            running = svc.get("ActiveState") in ("activating", "active", "reloading")
        else:  # no systemd (development): an unfinished, recent run counts as running
            running = bool(last and not last["finished"] and time.time() - last["started"] < 6 * 3600)
        rows = recordings(self.cfg, self.store()) if rows is None else rows
        started = last["started"] if running and last and not last["finished"] else None
        return {
            "running": running,
            "started": started,
            "next": next_run(tmr, started, time.time()),
            "timer": tmr.get("ActiveState"),
            "systemd": bool(units),
            "attention": sum(1 for r in rows if r["attention"]),
            "last": None
            if not last
            else {
                "id": last["id"],
                "started": last["started"],
                "finished": last["finished"],
                "stats": last["stats"],
                "errors": len(last["errors"]),
            },
        }

    @staticmethod
    def build_tag() -> str:
        b = build_info()
        return f" · {commit_link(b.get('commit'), b.get('short'))}" if b.get("commit") else ""

    def deploy_section(self) -> str:
        d = deploy_info(self.cfg)
        if not d:
            return ""
        facts = [
            ("Status", badge(d.get("status", "?"), DEPLOY_CLASS.get(d.get("status", ""), "muted"))),
            ("Last check", when(d.get("checked_at"))),
            ("Running", commit_link(d.get("commit"))),
            ("Last deployed", when(unix_ts("@" + str(d["deployed_at"])) if d.get("deployed_at") else None)),
        ]
        if d.get("target"):
            facts.append(("Next up", commit_link(d["target"])))
        if d.get("failed_commit"):
            facts.append(("Skipped (failed)", commit_link(d["failed_commit"])))
        out = (
            "<h2 id=deploy>Deploy</h2><div class=panel style='padding:16px 18px'><dl class=kv>"
            + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts)
            + f"<dt>Detail</dt><dd>{e(d.get('message'))}</dd></dl></div>"
        )
        try:
            lines = self.cfg.paths.state_file.with_name("deploy.log").read_text(errors="replace").splitlines()[-300:]
        except OSError:
            lines = []
        if lines:
            out += "<h2>Last deploy log</h2><div class=log>" + "".join(f"<div>{e(x)}</div>" for x in lines) + "</div>"
        return out

    def deploy_alert(self) -> str:
        d = deploy_info(self.cfg)
        if d.get("status") not in DEPLOY_PROBLEMS:
            return ""
        return (
            f"<div class=alert>{icon('alert')}<div><b>Deploy {e(d['status'])}:</b> {e(d.get('message'))}. "
            'See <a href="/system#deploy">System</a>.</div></div>'
        )

    def page(self, title: str, body: str, active: str = "", status: dict | None = None) -> str:
        status = status or self.status()
        drafts = self.pending_shorts()
        tabs = [
            ("/", "Overview", "overview"),
            ("/recordings", "Recordings", "video"),
            ("/shorts", "Shorts", "short"),
            ("/media", "Media", "media"),
            ("/runs", "Runs", "runs"),
            ("/logs", "Logs", "logs"),
            ("/system", "System", "system"),
        ]
        nav = "".join(
            f'<a href="{h}" class="{"on" if h == active else ""}">{icon(i)}<span class=l>{t}</span>'
            + (
                f'<span class=count data-attention-count data-n="{status["attention"]}">{status["attention"]}</span>'
                if i == "video"
                else ""
            )
            + (f'<span class=count data-n="{drafts}">{drafts}</span>' if i == "short" else "")
            + "</a>"
            for h, t, i in tabs
        )
        data = json.dumps(status).replace("</", "<\\/")
        return (
            "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            '<link rel=icon type="image/svg+xml" href="/favicon.svg">'
            f"<title>{e(title)} · MPC Service Uploader</title><style>{CSS}</style></head><body>"
            "<div class=progress id=progress></div><div class=app>"
            f'<aside class=side><a class=brand href="/"><span class=logo>{icon("upload")}</span>'
            f"<span>Service Uploader</span></a><nav class=nav>{nav}</nav>"
            "<div class=side-foot>"
            "<div class=status id=status data-state=idle><span class=dot></span>"
            "<div><div class=t>Idle</div><div class=s></div></div></div>"
            '<form method=post action="/run-now" data-async data-kind=run data-busy="Starting…">'
            f'<button class="primary block" title="Check the folder and process recordings now">'
            f"{icon('play')}Run now</button></form>"
            f"<div class=build>service-upload {e(__version__)}{self.build_tag()}</div></div></aside>"
            f"<div class=main><main>{body}</main></div></div>"
            "<div id=toasts></div>"
            f"<script type=application/json id=status-data>{data}</script>"
            f"<script>{JS}</script></body></html>"
        )

    # ---------------------------------------------------------------- pages
    def overview(self, q: dict) -> str:
        rows = recordings(self.cfg, self.store())
        status = self.status(rows=rows)
        with self.history() as h:
            last = h.last_run()
            errors = h.recent_errors(days=7)
            recent = h.recent_events(limit=25)

        attention = [r for r in rows if r["attention"]]
        active = [r for r in rows if r["active"] and not r["attention"]]
        clips = self.shorts_queue()
        waiting = _count(active)
        if clips:
            waiting["short" if len(clips) == 1 else "shorts"] = len(clips)
        done = sorted(
            (r for r in rows if r["stage"] == "done"),
            key=lambda r: r["rec"].get("uploaded_at") or iso_ts(r["rec"].get("updated")) or 0,
            reverse=True,
        )

        cards = [
            stat(
                "Needs attention",
                f"<span data-attention-count data-n={len(attention)}>{len(attention)}</span>",
                "held or failing recordings" if attention else "all clear",
                "/recordings?show=attention",
                "alert" if attention else "check",
                "warn" if attention else "ok",
            ),
            stat(
                "In the queue",
                len(active) + len(clips),
                " · ".join(f"{n} {k}" for k, n in waiting.items()) or "nothing waiting",
                "#queue" if active or clips else "/recordings",
                "pending",
            ),
        ]
        if done:
            d = done[0]["rec"]
            cards.append(
                stat(
                    "Last upload",
                    when(d.get("uploaded_at") or iso_ts(d.get("updated"))),
                    e(d.get("title") or done[0]["name"]),
                    rec_url(done[0]["name"]),
                    "upload",
                    small=True,
                )
            )
        else:
            cards.append(stat("Last upload", "none yet", "nothing uploaded so far", ic="upload", small=True))
        nxt = next_service(self.cfg)
        cards.append(
            stat(
                "Next service", f"{nxt:%a %b} {nxt.day}", f"{nxt:%H:%M} · recording expected", ic="calendar", small=True
            )
        )
        trims = [r["rec"].get("trim_source") for r in done if r["rec"].get("trim_source") not in (None, "none")][:8]
        if trims:
            audio = sum(1 for t in trims if t == "audio")
            dots = "".join(f"<i class={TRIM_CLASS.get(t, 'muted')} title='{e(t)}'></i>" for t in reversed(trims))
            cards.append(
                stat(
                    "Audio detection",
                    f"{audio}/{len(trims)}",
                    f"recent trims found by audio<div class=dots>{dots}</div>",
                    "/recordings?show=done",
                    "wave",
                    "warn" if trims[0] == "clock" else "",
                )
            )
        if last:
            st = last["stats"]
            res = (
                "still running, or it died"
                if not last["finished"]
                else " · ".join(f"{v} {k}" for k, v in st.items() if v) or "nothing new"
            )
            if last["errors"]:
                res += f" · {len(last['errors'])} errors"
            cards.append(
                stat(
                    "Last check",
                    when(last["started"]),
                    e(res),
                    f"/runs/{last['id']}",
                    "runs",
                    "bad" if last["errors"] else "",
                    small=True,
                )
            )
        else:
            cards.append(stat("Last check", "never", "no runs recorded yet", ic="runs", small=True))

        body = [
            flash(q),
            head("Overview", "What the uploader is doing, and anything that needs you."),
            self.deploy_alert(),
            *(self.old_video_alerts(r) for r in rows),
            "<div class=stats>",
            *cards,
            "</div>",
        ]
        body.append(f"<h2>Needs attention · {len(attention)}</h2><div id=attention>")
        body.append(
            "".join(self.attention_card(r) for r in attention)
            if attention
            else empty("<b>All clear.</b> Nothing needs you.", small=True)
        )
        body.append("</div>")
        if active or clips:
            body.append(
                f"<h2 id=queue>In the queue · {len(active) + len(clips)}</h2>" + self.recordings_table(active, clips)
            )
        body.append("<h2>Errors · last 7 days</h2>")
        if errors:
            body.append(
                "<div class=panel><table><thead><tr><th>When</th><th>Error</th></tr></thead><tbody>"
                + "".join(
                    f'<tr><td class=when><a href="/runs/{x["run_id"]}">{when(x["ts"])}</a></td><td>{e(x["msg"])}</td></tr>'
                    for x in errors[:30]
                )
                + "</tbody></table></div>"
            )
        else:
            body.append(empty("No errors this week.", small=True))
        body.append("<h2>Recent activity</h2>")
        body.append(self.events_table(recent, show_name=True) if recent else empty("Nothing has happened yet.", False))
        return self.page("Overview", "".join(body), "/", status)

    def attention_card(self, r: dict, compact: bool = False) -> str:
        rec, name = r["rec"], r["name"]
        held = r["stage"] == "held"
        label, cls = STAGE_STYLE[r["display"]]
        meta = [badge(label, cls)]
        if r.get("recorded"):
            meta.append(f"<span>recorded {when(r['recorded'])}</span>")
        if r.get("size"):
            meta.append(f"<span>{size(r['size'])}</span>")
        det = rec.get("detection")
        if det:
            meta.append(f"<span class=chip>{icon('wave')}{e(_det_summary(det))}</span>")
        actions = (
            self.held_forms(name, r)
            if held
            else (
                f"<span class=lbl>Retried automatically on the next run. After {self.cfg.watch.max_attempts} failures it "
                "is held here.</span>"
            )
        )
        return (
            f"<article class=rv{' data-item' if held else ''}>"
            f"<div class=rv-head><div class='rv-ic {'warn' if held else 'bad'}'>{icon('alert')}</div>"
            f"<div class=rv-title><a class=fname href='{e(rec_url(name))}'>{e(name)}</a>"
            f"<div class=meta>{''.join(meta)}</div></div></div>"
            f"<div class=rv-body><p class=problem>{r['note']}</p></div>"
            f"<div class=rv-actions>{actions}</div></article>"
        )

    def held_forms(self, name: str, r: dict) -> str:
        """What can be done about a held recording, which depends on how far it got."""
        rec = r["rec"]
        if rec.get("unclear"):
            return self.settle_form(name)
        # Once an upload has begun it can only be carried on: a new trim could publish it twice.
        return self.process_form(r) + ("" if rec.get("upload_session") else self.release_form(name, r))

    def settle_form(self, name: str) -> str:
        hid = f'<input type=hidden name=name value="{e(name)}">'
        return (
            "<a href='https://studio.youtube.com/' target=_blank rel=noopener>Open YouTube Studio</a>"
            f'<form method=post action="/settle-upload" data-async data-busy="Saving…">{hid}'
            "<span class=group><input name=video placeholder='https://youtu.be/…' required "
            "aria-label=\"The video's link\"><button class=primary>It's there</button></span></form>"
            f'<form method=post action="/settle-upload" data-async data-busy="Saving…" '
            f'data-confirm="Click again: not there, upload it">{hid}'
            "<button class=ghost name=mode value=missing>It isn't there: upload it</button></form>"
        )

    def settle_action(self, form: dict[str, str]) -> tuple[str, str]:
        name, missing = form.get("name", ""), form.get("mode") == "missing"
        try:
            settle_upload(self.cfg, name, None if missing else parse_video_id(form.get("video", "")), via="dashboard")
        except (ValueError, OSError, RuntimeError) as ex:
            msg = str(ex)
            return "", msg + (": try again when it finishes" if "in progress" in msg else "")
        if missing:
            return f"{name} uploads on the next run.", ""
        return f"Noted: {name} is on YouTube. The next run finishes it off.", ""

    def release_form(self, name: str, r: dict) -> str:
        plan = plan_recording(name, self.cfg.schedule)
        guess = fmt_seconds(plan.clock_cut) if plan and plan.clock_cut else ""
        hid = f'<input type=hidden name=name value="{e(name)}">'
        return (
            f'<form method=post action="/release" data-async data-busy="Releasing…">{hid}'
            f"<span class=lbl>Watch the start, then release with a cut point:</span> "
            f'<span class=group><input name=trim placeholder="mm:ss" value="{e(guess)}" '
            f'title="Seconds or minutes:seconds to cut from the start" inputmode=numeric>'
            f"<button class=primary name=mode value=trim>{icon('check')}Release</button></span></form>"
            f'<form method=post action="/release" data-async data-busy="Releasing…" '
            f'data-confirm="Click again: keep the whole recording">{hid}'
            f"<button class=ghost name=mode value=none>Release with no trim</button></form>"
        )

    def can_process(self, r: dict) -> bool:
        """Worth a Process button: it's here, not on YouTube, and wouldn't just be held again."""
        if not r.get("file"):
            return False
        return r["stage"] in ("new", "seen", "rendered", "skipped") or (
            r["stage"] == "held"
            and not r["rec"].get("unclear")
            and (bool(r["rec"].get("attempts")) or resumable(r["rec"]))
        )

    def process_form(self, r: dict) -> str:
        if not self.can_process(r):
            return ""
        return (
            '<form method=post action="/process" data-async data-kind=run data-busy="Starting…" '
            'data-confirm="Click again to upload">'
            f'<input type=hidden name=name value="{e(r["name"])}">'
            f"<button title='Process only this recording and upload it to YouTube'>{icon('upload')}Process</button></form>"
        )

    @staticmethod
    def can_reupload(r: dict) -> bool:
        return r["stage"] == "done" and bool(r.get("file"))

    def reupload_panel(self, r: dict) -> str:
        if not self.can_reupload(r):
            return ""
        cut = fmt_seconds(r["rec"].get("trim_seconds") or 0.0)
        return (
            "<h2 id=reupload>Correct the trim</h2>"
            f"<div class='panel limit'><div><b>Now cut at {cut}</b><div class=s>Type how far into the original "
            "recording the video should start (0 keeps all of it). It's rendered again and uploaded as a new public "
            "video with a new link. The current video stays up until you delete it in YouTube Studio; "
            "there's a reminder once the new one is up.</div></div>"
            '<div class=acts><form method=post action="/reupload" data-async data-kind=run data-busy="Starting…" '
            'data-confirm="Click again to upload">'
            f'<input type=hidden name=name value="{e(r["name"])}">'
            f'<span class=group><input name=trim value="{cut}" placeholder="mm:ss" required '
            'aria-label="New cut point" title="Seconds, minutes:seconds or hours:minutes:seconds">'
            f"<button class=primary>{icon('retry')}Re-render and upload</button></span></form></div></div>"
        )

    @staticmethod
    def old_video_alerts(r: dict) -> str:
        """Reminders to remove videos that a re-upload has replaced, once the new one is up."""
        if not r["rec"].get("video_id"):
            return ""
        return "".join(
            f"<div class='alert warn'>{icon('alert')}<div><b>The old version is still on YouTube.</b> "
            f"<a href='{e(rec_url(r['name']))}'>{e(r['name'])}</a> has been re-uploaded. Check the new video, then "
            f'<a href="{e(studio_url(v["video_id"]))}" target=_blank rel=noopener>open the old one in YouTube Studio'
            f"</a> ({e(v['video_id'])}) and delete it."
            '<form method=post action="/old-removed" data-async data-reload data-busy="Saving…" '
            'style="margin:8px 0 0">'
            f'<input type=hidden name=name value="{e(r["name"])}">'
            f'<input type=hidden name=video_id value="{e(v["video_id"])}">'
            "<button>I've deleted it</button></form></div></div>"
            for v in old_videos(r["rec"])
        )

    def queue_form(self, r: dict) -> str:
        if r["stage"] != "skipped" or not r.get("file"):
            return ""
        return (
            '<form method=post action="/queue" data-async data-reload data-busy="Queueing…" '
            'data-confirm="Click again to queue">'
            f'<input type=hidden name=name value="{e(r["name"])}">'
            "<button class=ghost title='Put this recording in the queue, to upload within the daily limit'>"
            "Queue</button></form>"
        )

    def recordings_table(self, rows: list[dict], clips: list[dict] | None = None) -> str:
        """``clips`` (see shorts_queue) are listed after the recordings, in the same columns."""
        out = []
        jobs = load_shorts(self.cfg)["jobs"]
        for r in rows:
            rec = r["rec"]
            label, cls = STAGE_STYLE[r["display"]]
            name = (
                f"<span class=path>{e(r['name'])}</span>"
                if r["stage"] == "ignored"
                else f"<a class=fname href='{e(rec_url(r['name']))}'>{e(r['name'])}</a>"
            )
            fix = f"<a href='{e(rec_url(r['name']))}#reupload'>Fix trim</a>" if self.can_reupload(r) else ""
            out.append(
                f"<tr class='{'ignored' if r['stage'] == 'ignored' else ''}'>"
                f"<td class=when>{when(r['recorded'])}</td>"
                f"<td>{badge(label, cls)}</td>"
                f"<td>{name}<div class=note>{r['note']}</div></td>"
                f"<td class=nowrap>{trim_cell(rec)}</td>"
                f"<td class=nowrap>{video_cell(rec)}</td>"
                f"<td class='num muted nowrap'>{size(r['size'])}</td>"
                f"<td class=nowrap><div class=acts>{self.queue_form(r)}{self.process_form(r)}{self.make_button(r, jobs)}{fix}</div></td></tr>"
            )
        for c in clips or []:
            label, cls = c["status"]
            out.append(
                f"<tr><td class=when>{when(c['ts'])}</td><td>{badge(label, cls)}</td>"
                f"<td><a class=fname href='{e(c['href'])}'>{e(c['title'])}</a> "
                f"<span class=chip>{icon('short')}Shorts</span><div class=note>{e(c['note'])}</div></td>"
                f"<td class=nowrap>{e(c['clip']) or '<span class=dim>–</span>'}</td><td><span class=dim>–</span></td>"
                f"<td class='num muted nowrap'>{size(c['size'])}</td>"
                "<td class=nowrap><div class=acts><a href=/shorts>Open Shorts</a></div></td></tr>"
            )
        date, what = ("Date", "Item") if clips else ("Recorded", "Recording")
        return (
            f"<div class='panel scroll'><table><thead><tr><th>{date}</th><th>Stage</th><th>{what}</th>"
            "<th>Trim</th><th>YouTube</th><th class=num>Size</th><th></th></tr></thead><tbody>"
            + "".join(out)
            + "</tbody></table></div>"
        )

    def limit_card(self) -> str:
        cfg = self.cfg
        used = limits.uploads_today(self.store(), shorts=published_times(cfg))
        limit, over = limits.limit_today(cfg), limits.override(cfg)
        sub = (
            f"Changed for today only: goes back to {cfg.youtube.daily_limit} at midnight."
            if over is not None
            else "Resets at midnight. Raise it for today to catch up."
        )
        reset = (
            '<form method=post action="/limit" data-async data-reload><input type=hidden name=limit value="">'
            f"<button class=ghost>Back to {cfg.youtube.daily_limit}</button></form>"
            if over is not None
            else ""
        )
        return (
            f"<div class='panel limit'><div><b>{used} of {limit} uploads used today</b><div class=s>{sub}</div></div>"
            '<div class=acts><form method=post action="/limit" data-async data-reload><span class=group>'
            f"<input type=number name=limit min=0 max={limits.YOUTUBE_MAX} value={limit} required "
            "aria-label='Uploads allowed today'><button>Set for today</button></span></form>"
            f"{reset}</div></div>"
        )

    def queue_card(self, n: int) -> str:
        return (
            f"<div class='panel limit'><div><b>Upload the backlog</b><div class=s>Queues all {n}, oldest first, up to "
            "the daily limit. Includes any you've already put on YouTube yourself.</div></div>"
            '<div class=acts><form method=post action="/queue-skipped" data-async data-reload '
            f'data-confirm="Click again: upload all {n}"><button>{icon("upload")}Queue all {n}</button></form></div></div>'
        )

    def limit_action(self, form: dict[str, str]) -> tuple[str, str]:
        text = form.get("limit", "").strip()
        try:
            n = int(text) if text else None
        except ValueError:
            return "", "The limit must be a whole number."
        try:
            limits.set_override(self.cfg, n)
        except (ValueError, OSError) as ex:
            return "", str(ex)
        if n is None:
            return f"Back to {self.cfg.youtube.daily_limit} uploads a day.", ""
        return f"Up to {n} uploads today. Back to {self.cfg.youtube.daily_limit} at midnight.", ""

    def queue_action(self, only: str | None = None) -> tuple[str, str]:
        try:
            n = queue_skipped(self.cfg, only)
        except (OSError, RuntimeError) as ex:
            msg = str(ex)
            return "", msg + (": try again when it finishes" if "in progress" in msg else "")
        if only is not None:
            if not n:
                return "", f"{only or 'That recording'} is not skipped, or has left the watch folder."
            return f"Queued {only}. It's processed in turn, up to the daily limit.", ""
        return f"Queued {n}, oldest first. They start on the next run.", ""

    def recordings_page(self, q: dict) -> str:
        rows = recordings(self.cfg, self.store())
        show = q.get("show", "queue")
        views = {
            "queue": ("Queue", lambda r: r["stage"] not in ("done", "skipped")),
            "attention": ("Needs attention", lambda r: r["attention"]),
            "done": ("Uploaded", lambda r: r["stage"] == "done"),
            "skipped": ("Skipped", lambda r: r["stage"] == "skipped"),
            "all": ("All", lambda r: True),
        }
        if show not in views:
            show = "queue"
        picked = [r for r in rows if views[show][1](r)]
        seg = (
            "<div class=seg>"
            + "".join(
                f'<a href="/recordings?show={k}" class="{"on" if k == show else ""}">{t}'
                f"<span class=n>{sum(1 for r in rows if f(r))}</span></a>"
                for k, (t, f) in views.items()
            )
            + "</div>"
        )
        blank = {
            "queue": "Nothing waiting. New recordings appear here as soon as they land in the watch folder.",
            "attention": "<b>All clear.</b> Nothing held or failing.",
            "done": "Nothing uploaded yet.",
            "skipped": "Nothing skipped. Recordings already old when first seen would be listed here.",
            "all": "No recordings yet.",
        }[show]
        body = head(
            "Recordings",
            f"Work to do and work done. Watching <span class=path>{e(self.cfg.paths.watch_dir.as_posix())}</span>.",
            seg,
        )
        body += self.limit_card()
        n = sum(1 for r in picked if r["stage"] == "skipped" and r.get("file"))
        if show == "skipped" and n:
            body += self.queue_card(n)
        body += self.recordings_table(picked) if picked else empty(blank, show == "attention")
        return self.page("Recordings", body, "/recordings")

    def recording_page(self, name: str, q: dict) -> str | None:
        rows = {r["name"]: r for r in recordings(self.cfg, self.store())}
        with self.history() as h:
            events = h.events_for(name)
        r = rows.get(name)
        if r is None and not events:
            return None
        r = r or {
            "name": name,
            "rec": {},
            "stage": "done",
            "display": "done",
            "note": "",
            "recorded": None,
            "size": None,
            "attention": False,
        }
        rec = r["rec"]
        label, cls = STAGE_STYLE[r["display"]]

        def fact(k, v, n=""):
            note = f"<div class=n>{n}</div>" if n else ""
            return f"<div class=fact><div class=k>{k}</div><div class=v>{v}</div>{note}</div>"

        facts = [fact("Stage", badge(label, cls), r["note"])]
        facts.append(fact("Recorded", when(r["recorded"]), f"{size(r['size'])}" if r.get("size") else ""))
        if "trim_seconds" in rec:
            facts.append(fact("Trim", trim_cell(rec), e(rec.get("trim_reason") or "")))
        det = rec.get("detection")
        if det:
            facts.append(fact("Audio detection", e(_det_summary(det)), e(det.get("reason") or "")))
        if rec.get("rendered_at"):
            took = f"took {fmt_seconds(rec['render_seconds'])}" if rec.get("render_seconds") else ""
            facts.append(fact("Rendered", when(rec["rendered_at"]), took))
        if rec.get("video_id"):
            link = (
                f'<a href="{e(studio_url(rec["video_id"]))}" target=_blank rel=noopener>{icon("external")}'
                "Open in YouTube Studio</a>"
            )
            facts.append(fact("Uploaded", when(rec.get("uploaded_at")), f"{e(rec.get('title'))}<br>{link}"))
        facts.append(self.email_fact(r))
        if rec.get("last_error") and r["stage"] != "done":
            facts.append(fact("Last error", f"attempt {e(rec.get('attempts', 1))}", e(rec["last_error"])))

        where = self.cfg.paths.watch_dir
        body = [
            flash(q),
            head(
                e(name),
                f"in <span class=path>{e(where.as_posix())}/</span>",
                f"{self.queue_form(r)}{self.process_form(r)}{self.make_button(r, load_shorts(self.cfg)['jobs'])}"
                '<a href="/recordings">← All recordings</a>',
            ),
        ]
        body.append(self.old_video_alerts(r))
        if r["stage"] == "held":
            body.append(
                f"<div class='alert warn'>{icon('alert')}<div><b>Held for review.</b> {r['note']}</div></div>"
                f"<div class=rv><div class=rv-actions style='padding-left:20px'>"
                f"{self.held_forms(name, r).replace('data-async', 'data-async data-reload')}</div></div>"
            )
        elif r["stage"] == "skipped":
            body.append(
                f"<div class='alert'>{icon('alert')}<div><b>Skipped.</b> {r['note']}</div></div>"
                f"<div class=rv><div class=rv-actions style='padding-left:20px'>"
                f"{self.release_form(name, r).replace('data-async', 'data-async data-reload')}</div></div>"
            )
        body.append(f"<div class=facts>{''.join(facts)}</div>")
        body.append(self.reupload_panel(r))
        body.append(f"<h2>History · {len(events)}</h2>")
        body.append(self.events_table(events, show_run=True) if events else empty("No history yet.", False, True))
        cmds = [
            ("Status of every recording", "service-upload status"),
            ("Release with a manual trim (seconds)", f'service-upload release "{name}" --trim 838'),
            ("Service log", "journalctl -u service-upload -e"),
        ]
        body.append(
            "<h2>Shell</h2><div class=panel style='padding:14px 16px 4px'>"
            + "".join(f"<div class=cmd-label>{e(label)}</div><pre>{e(cmd)}</pre>" for label, cmd in cmds)
            + "</div>"
        )
        return self.page(name, "".join(body), "/recordings")

    def events_table(self, events: list[dict], show_name: bool = False, show_run: bool = False) -> str:
        rows = []
        for ev in events:
            run = ""
            if show_run or show_name:
                run = (
                    f'<div><a href="/runs/{ev["run_id"]}">run {ev["run_id"]}</a></div>'
                    if ev.get("run_id")
                    else "<div class=dim>by hand</div>"
                )
            name = f"<td><a class=fname href='{e(rec_url(ev['name']))}'>{e(ev['name'])}</a></td>" if show_name else ""
            vid = (ev.get("data") or {}).get("video_id")
            extra = (
                f' · <a href="{e(studio_url(vid))}" target=_blank rel=noopener>Studio</a>'
                if vid and ev["outcome"] == "uploaded"
                else ""
            )
            rows.append(
                f"<tr><td class=when>{when(ev['ts'])}{run}</td><td>{badge(ev['outcome'])}</td>"
                f"{name}<td>{e(ev.get('detail') or '')}{extra}</td></tr>"
            )
        th_name = "<th>Recording</th>" if show_name else ""
        return (
            f"<div class='panel scroll'><table><thead><tr><th>When</th><th>What</th>{th_name}<th>Detail</th></tr>"
            "</thead><tbody>" + "".join(rows) + "</tbody></table></div>"
        )

    def runs_page(self, q: dict) -> str:
        quiet = q.get("quiet") == "1"
        before = int(q["before"]) if q.get("before", "").isdigit() else None
        with self.history() as h:
            runs = h.runs(limit=50, before=before, include_quiet=quiet)

        def n(v, cls=""):
            return f'<td class="num {cls}">{v}</td>' if v else '<td class="num zero">–</td>'

        rows = []
        for r in runs:
            st = r["stats"]
            status = (
                badge("unfinished", "warn")
                if not r["finished"]
                else badge("errors", "bad")
                if r["errors"]
                else badge("ok", "ok")
                if not r["quiet"]
                else badge("quiet", "muted")
            )
            rows.append(
                f'<tr><td class=when><a href="/runs/{r["id"]}">{when(r["started"])}</a></td><td>{status}</td>'
                f'<td class="num muted">{duration(r["started"], r["finished"])}</td>'
                + "".join(n(st.get(k, 0)) for k in ("new", "rendered", "uploaded", "held"))
                + n(len(r["errors"]))
                + "</tr>"
            )
        seg = (
            f'<div class=seg><a href="/runs" class="{"" if quiet else "on"}">With activity</a>'
            f'<a href="/runs?quiet=1" class="{"on" if quiet else ""}">All runs</a></div>'
        )
        more = ""
        if len(runs) == 50:
            more = (
                f'<div class=pager><a href="/runs?{urlencode({"before": runs[-1]["id"], "quiet": int(quiet)})}">'
                "Older runs →</a></div>"
            )
        table = (
            (
                "<div class='panel scroll'><table><thead><tr><th>Started</th><th>Result</th><th class=num>Took</th>"
                "<th class=num>New</th><th class=num>Rendered</th><th class=num>Uploaded</th><th class=num>Held</th>"
                "<th class=num>Errors</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
            )
            if rows
            else empty(
                "No runs yet." if quiet else "No runs with activity yet. Quiet checks are under All runs.", False
            )
        )
        body = head("Runs", "Every check of the watch folder. Open one for what it did and its full log.", seg)
        return self.page("Runs", body + table + more, "/runs")

    def run_page(self, run_id: int) -> str | None:
        with self.history() as h:
            r = h.run(run_id)
            if r is None:
                return None
            events, logs = h.events(run_id), h.logs(run_id)
        st = r["stats"]
        summary = " · ".join(f"{v} {k}" for k, v in st.items() if v) or "nothing to do"
        sub = f"{when(r['started'])} on {e(r['host'])} · took {duration(r['started'], r['finished'])} · {e(summary)}"
        body = [head(f"Run {r['id']}", sub, '<a href="/runs">← All runs</a>')]
        if not r["finished"]:
            body.append(
                f"<div class=alert>{icon('alert')}<div>This run hasn't finished: it's still going (renders take a "
                "while), or it was killed. Check <code>journalctl -u service-upload</code>.</div></div>"
            )
        if r["errors"]:
            body.append(
                f"<div class=alert>{icon('alert')}<div><b>{len(r['errors'])} error(s)</b><ul class=errors>"
                + "".join(f"<li>{e(x)}</li>" for x in r["errors"])
                + "</ul></div></div>"
            )
        body.append(f"<h2>Recordings · {len(events)}</h2>")
        body.append(
            self.events_table(events, show_name=True) if events else empty("Nothing changed in this run.", False, True)
        )
        body.append(f"<h2>Log · {len(logs)} lines</h2>")
        body.append(self.log_block(logs) if logs else empty("No log lines.", False, True))
        live = "" if r["finished"] else " data-live"  # keeps updating until the run finishes
        return self.page(f"Run {run_id}", f"<div id=live{live}>{''.join(body)}</div>", "/runs")

    @staticmethod
    def log_block(lines: list[dict], show_run: bool = False) -> str:
        def line(x):
            run = f'<a class=r href="/runs/{x["run_id"]}">#{x["run_id"]}</a>' if show_run else ""
            ts = time.strftime("%m-%d %H:%M:%S" if show_run else "%H:%M:%S", time.localtime(x["ts"]))
            return (
                f'<div class="{e(x["level"])}">{run}<span class=t>{ts}</span> '
                f"<span class=lv>{e(x['level'])}</span>{e(x['msg'])}</div>"
            )

        return "<div class=log>" + "".join(line(x) for x in lines) + "</div>"

    def logs_page(self, q: dict) -> str:
        warn = q.get("level") == "warning"
        with self.history() as h:
            lines = h.recent_logs(limit=500, min_level="WARNING" if warn else None)
        seg = (
            f'<div class=seg><a href="/logs" class="{"" if warn else "on"}">Everything</a>'
            f'<a href="/logs?level=warning" class="{"on" if warn else ""}">Warnings &amp; errors</a></div>'
        )
        body = head(
            "Logs",
            "The last 500 lines from every run, newest at the bottom, updated every 5 seconds. Everything else is in "
            "<code>journalctl -u service-upload</code>.",
            seg,
        )
        log_html = self.log_block(lines, show_run=True) if lines else empty("No log lines yet.", not warn)
        body += f"<div id=live data-live>{log_html}</div>"
        return self.page("Logs", body, "/logs")

    def system_page(self) -> str:
        cfg, units = self.cfg, systemd_state()
        checks = health_checks(cfg)
        failing = [c for c in checks if not c.ok]
        body = [head("System", "Is everything in place for Sunday?")]
        if failing:
            body.append(
                f"<div class=alert>{icon('alert')}<div><b>{len(failing)} check(s) failing:</b> "
                + ", ".join(e(c.label) for c in failing)
                + "</div></div>"
            )

        # --- services
        svc, tmr = units.get(SERVICE, {}), units.get(TIMER, {})
        cards = []
        if units:
            cards.append(
                stat(
                    "Timer",
                    e(tmr.get("ActiveState", "?")),
                    "next check " + when(unix_ts(tmr.get("NextElapseUSecRealtime"))),
                    ic="pending",
                    cls="" if tmr.get("ActiveState") == "active" else "warn",
                    small=True,
                )
            )
            result = svc.get("Result", "")
            cards.append(
                stat(
                    "Uploader service",
                    e(svc.get("ActiveState", "?")),
                    f"last result: {e(result or '–')}",
                    ic="runs",
                    cls="bad" if result not in ("", "success") else "",
                    small=True,
                )
            )
        else:
            cards.append(stat("Timer", "unknown", "systemd isn't available here", ic="pending", small=True))

        # --- storage
        for label, folder in (("Render disk", cfg.paths.work_dir), ("Recordings share", cfg.paths.watch_dir)):
            cards.append(self.storage_card(label, folder))

        # --- credentials
        tok = cfg.youtube.token
        if tok.is_file():
            cards.append(
                stat(
                    "YouTube sign-in",
                    "token present",
                    "last written " + when(tok.stat().st_mtime),
                    ic="check",
                    cls="ok",
                    small=True,
                )
            )
        else:
            cards.append(
                stat(
                    "YouTube sign-in",
                    "no token",
                    "upload token.json below",
                    href="#files",
                    ic="alert",
                    cls="bad",
                    small=True,
                )
            )
        # --- what's installed, and auto-deploy
        b, d = build_info(), deploy_info(cfg)
        if b.get("commit"):
            cards.append(
                stat(
                    "Installed",
                    commit_link(b["commit"], b.get("short")),
                    f"{e(b.get('subject'))}<br>installed {when(b.get('installed_at'))}",
                    ic="upload",
                    small=True,
                )
            )
        if d.get("status"):
            dtimer = units.get(DEPLOY_TIMER, {}).get("ActiveState")
            off = " · <b>timer off</b>" if units and dtimer != "active" else ""
            cards.append(
                stat(
                    "Auto-deploy",
                    badge(d["status"], DEPLOY_CLASS.get(d["status"], "muted")),
                    f"{e(d.get('message'))}<br>checked {when(d.get('checked_at'))}{off}",
                    href="#deploy",
                    ic="runs",
                    cls="bad" if d["status"] in DEPLOY_PROBLEMS else "",
                    small=True,
                )
            )
        body.append("<div class=stats>" + "".join(cards) + "</div>")
        body.append(self.files_section(units))
        body.append(self.email_section())

        # --- checks
        body.append(
            "<h2>Checks</h2><div class='panel scroll'><table><thead><tr><th>Group</th><th>Check</th>"
            "<th>Result</th><th>Detail</th></tr></thead><tbody>"
        )
        body.append(
            "".join(
                f"<tr><td class=muted>{e(c.group)}</td><td>{e(c.label)}</td>"
                f"<td>{badge('ok', 'ok') if c.ok else badge('failing', 'bad')}</td>"
                f"<td class=path>{e(c.detail)}</td></tr>"
                for c in checks
            )
            + "</tbody></table></div>"
        )

        # --- folders
        folders = [
            ("Incoming", cfg.paths.watch_dir),
            ("Scratch renders", cfg.paths.work_dir),
        ]
        body.append(
            "<h2>Folders</h2><div class='panel scroll'><table><thead><tr><th>Folder</th><th>Path</th>"
            "<th class=num>Files</th><th class=num>Size</th></tr></thead><tbody>"
        )
        for label, path in folders:
            n, total = folder_usage(path)
            body.append(
                f"<tr><td>{e(label)}</td><td class=path>{e(path.as_posix())}</td>"
                f"<td class=num>{n}</td><td class='num muted'>{size(total)}</td></tr>"
            )
        body.append("</tbody></table></div>")

        # --- settings
        s, w, rd = cfg.schedule, cfg.watch, cfg.render
        day = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][s.service_weekday]
        settings = [
            ("Service", f"{day} {s.service_time:%H:%M}"),
            ("Clock fallback cut", f"{s.pre_cut_seconds:.0f}s before the service time"),
            (
                "Audio search window",
                f"{s.search_before_minutes:.0f} min before to {s.search_after_minutes:.0f} min after",
            ),
            (
                "Pre-roll reference",
                str(preroll_reference(cfg) or "learned from the opening of each recording"),
            ),
            ("Held when audio and clock differ by", f"more than {s.max_disagreement_minutes:.0f} min"),
            ("Held when recording starts", f"more than {s.max_early_minutes:.0f} min early"),
            ("Pad before detected start", f"{s.audio_pad_seconds:g}s"),
            ("File must be stable for", f"{w.min_age_minutes:g} min, same size on two checks"),
            ("Held after", f"{w.max_attempts} failures in a row"),
            ("Daily upload limit", f"{cfg.youtube.daily_limit}, resets at midnight"),
            ("Colour preset", rd.eq),
            ("Loudness", rd.loudnorm),
            ("Output", f"{rd.width}×{rd.height} @ {rd.fps} fps, x264 crf {rd.crf}"),
            ("YouTube title", cfg.youtube.title_template),
            ("Privacy", "public: live as soon as it uploads"),
            ("History kept", f"{cfg.dashboard.history_days} days (quiet checks: a week)"),
        ]
        body.append(self.deploy_section())
        body.append(
            "<h2>Settings</h2><div class=panel style='padding:16px 18px'><dl class=kv>"
            + "".join(f"<dt>{e(k)}</dt><dd>{e(v)}</dd>" for k, v in settings)
            + "</dl></div>"
        )
        return self.page("System", "".join(body), "/system")

    @staticmethod
    def storage_card(label: str, folder: Path) -> str:
        try:
            du = disk_usage(folder)
        except OSError:
            return stat(label, "unavailable", e(str(folder)), ic="system", cls="bad", small=True)
        pct = du.used / du.total * 100
        cls = "bad" if pct > 90 else "warn" if pct > 75 else ""
        return stat(
            label,
            f"{size(du.free)} free",
            f"{size(du.used)} of {size(du.total)} used"
            f"<div class='bar {cls}'><span style='width:{pct:.0f}%'></span></div>",
            ic="system",
            cls=cls,
            small=True,
        )

    def files_section(self, units: dict) -> str:
        rows = files_mod.status(self.cfg)
        out = ["<h2 id=files>Files the uploader needs</h2>"]
        if not self.password:
            out.append(
                f"<div class='alert warn'>{icon('alert')}<div><b>Uploading here is off</b> until the dashboard has a "
                "password, since these files control what gets published. Put <span class=path>WEB_PASSWORD=…</span> "
                "in <span class=path>/etc/service-upload/env</span>, then "
                "<span class=path>systemctl restart service-upload-web</span>.</div></div>"
            )
        elif all(r["present"] for r in rows) and units and units.get(TIMER, {}).get("ActiveState") != "active":
            out.append(
                f"<div class='alert warn'>{icon('alert')}<div><b>All three are in place, but the weekly timer is "
                "off.</b> Turn it on in the container: <span class=path>systemctl enable --now service-upload.timer"
                "</span>.</div></div>"
            )
        out.append("<div class=files>")
        for r in rows:
            if r["present"]:
                st, meta = badge("present", "ok"), f"{size(r['size'])} · {when(r['mtime'])}"
            else:
                st, meta = badge("missing", "bad"), "not uploaded yet"
            if self.password:
                verb = "Replace…" if r["present"] else "Upload…"
                act = (
                    f"<form method=post action='/upload/{r['key']}' data-upload "
                    f"data-max={r['max_bytes']} data-label='{e(r['label'])}'>"
                    f"<label class=btn>{icon('upload')}<span class=t>{verb}</span>"
                    f"<input type=file accept='{e(r['accept'])}' aria-label='Upload {e(r['label'])}'></label></form>"
                )
            else:
                act = "<span class=dim>needs a password</span>"
            out.append(
                f"<div class='fc{'' if r['present'] else ' missing'}'>"
                f"<div class=fc-top><b>{e(r['label'])}</b>{st}</div>"
                f"<div class=what>{e(r['what'])}</div>"
                f"<div class=path>{e(r['path'].as_posix())}</div>"
                f"<div class=fc-foot><span class=meta>{meta}</span>{act}</div></div>"
            )
        out.append("</div>")
        return "".join(out)

    def upload_action(self, key: str, src, length: int) -> tuple[str, str]:
        n = files_mod.NEEDED[key]
        try:
            summary = files_mod.save_upload(self.cfg, key, src, length)
        except files_mod.UploadError as ex:
            return "", f"{n.label} not saved: {ex}"
        except OSError as ex:
            log.exception("saving %s", n.label)
            return "", f"{n.label} not saved: {ex.strerror or ex}"
        log.info("%s replaced from the dashboard (%s)", n.label, summary)
        return f"Saved {n.label} ({summary}).", ""

    # ---------------------------------------------------------------- email
    def email_section(self) -> str:
        s = notify.load(self.cfg)
        out = ["<h2 id=email>Email when a service is uploaded</h2>"]
        if not self.password:
            return "".join(out) + (
                f"<div class='alert warn'>{icon('alert')}<div><b>Setting up email is off</b> until the dashboard has a "
                "password, since it stores a mail password. Put <span class=path>WEB_PASSWORD=…</span> in "
                "<span class=path>/etc/service-upload/env</span>, then "
                "<span class=path>systemctl restart service-upload-web</span>.</div></div>"
            )
        if s.enabled and s.problems():
            out.append(
                f"<div class='alert warn'>{icon('alert')}<div><b>Email is on, but nothing can be sent yet:</b> "
                f"{e('; '.join(s.problems()))}.</div></div>"
            )
        status = (
            badge("on", "ok", f"on · to {len(s.recipients)} address{'es' if len(s.recipients) != 1 else ''}")
            if s.enabled
            else badge("off", "muted")
        )
        security = "".join(
            f"<option value={k}{' selected' if s.security == k else ''}>{label}</option>"
            for k, label in (
                ("starttls", "STARTTLS (usually port 587)"),
                ("ssl", "SSL/TLS (usually port 465)"),
                ("none", "None (not recommended)"),
            )
        )
        pw_hint = "Saved. Leave blank to keep it." if s.password else "For Gmail, an app password."
        out.append(
            "<div class=panel><form class=form method=post action='/email' data-async data-reload data-busy='Saving…'>"
            f"<div class=full style='display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap'>"
            f"<label class=check><input type=checkbox name=enabled value=1{' checked' if s.enabled else ''}>"
            f"Email the link after each upload</label>{status}</div>"
            "<div class='full note'>Once a service is on YouTube, everyone below gets an email with its link, asking "
            "for it to go in this week's eblast. A corrected re-upload sends the new link too.</div>"
            "<div class=sep></div>"
            "<label for=em-to>Send to</label><div>"
            f"<textarea id=em-to name=recipients rows=3 placeholder='you@example.com&#10;office@church.org'>"
            f"{e(chr(10).join(s.recipients))}</textarea>"
            "<div class=hint>One address per line: yourself and the church office.</div></div>"
            "<label for=em-alerts>Send problems to</label><div>"
            f"<textarea id=em-alerts name=alert_recipients rows=2 placeholder='you@example.com'>"
            f"{e(chr(10).join(s.alert_recipients))}</textarea>"
            "<div class=hint>Whoever looks after the uploader. They're told when a recording is held or keeps "
            "failing, none has arrived after a service, or an update can't be installed. Works even with the "
            "email above turned off. Blank: nobody is told.</div></div>"
            "<label for=em-from>From</label><div>"
            f"<input id=em-from name=sender value='{e(s.sender)}' placeholder='Service Uploader &lt;you@gmail.com&gt;'>"
            "<div class=hint>Usually the same address you sign in with below.</div></div>"
            "<div class=sep></div>"
            "<label for=em-host>Mail server</label><div><div class=row2>"
            f"<input id=em-host name=smtp_host value='{e(s.smtp_host)}' placeholder='smtp.gmail.com'>"
            f"<input name=smtp_port type=number min=1 max=65535 value='{s.smtp_port}' aria-label='Port' "
            "style='max-width:110px'></div>"
            "<div class=hint>For Gmail: smtp.gmail.com, port 587, STARTTLS, your Gmail address as the user name, "
            "and an <a href='https://myaccount.google.com/apppasswords' target=_blank rel=noopener>app password</a> "
            "(needs 2-step verification on the account).</div></div>"
            f"<label for=em-sec>Security</label><div><select id=em-sec name=security>{security}</select></div>"
            "<label for=em-user>User name</label><div>"
            f"<input id=em-user name=username value='{e(s.username)}' autocomplete=off placeholder='you@gmail.com'>"
            "</div>"
            "<label for=em-pw>Password</label><div>"
            "<input id=em-pw name=password type=password autocomplete=new-password "
            f"placeholder='{'••••••••' if s.password else ''}'>"
            f"<div class=hint>{pw_hint}</div></div>"
            "<div class=sep></div>"
            "<label for=em-subj>Subject</label><div>"
            f"<input id=em-subj name=subject value='{e(s.subject or notify.DEFAULT_SUBJECT)}'></div>"
            "<label for=em-body>Message</label><div>"
            f"<textarea id=em-body name=body rows=12>{e(s.body or notify.DEFAULT_BODY)}</textarea>"
            f"<div class=hint>Fill-ins: {e(notify.FIELDS)}. {{title}} is the YouTube title and {{link}} the video's "
            "link. A re-upload adds a note that it replaces the earlier link.</div></div>"
            "<div class=acts>"
            f"<button class=primary name=do value=save>{icon('check')}Save</button>"
            "<button name=do value=test title='Save these settings, then send a sample to everyone on the list'>"
            "Save and send a test</button></div>"
            "</form></div>"
        )
        return "".join(out)

    def email_action(self, form: dict[str, str]) -> tuple[str, str]:
        if not self.password:
            return "", "Set a dashboard password (WEB_PASSWORD) first: these settings include a mail password."
        try:
            s = notify.from_form(form, notify.load(self.cfg))
            notify.save(self.cfg, s)
        except notify.EmailError as ex:
            return "", f"Not saved: {ex}."
        except OSError as ex:
            log.exception("saving email settings")
            return "", f"Not saved: {ex.strerror or ex}"
        log.info("email settings changed from the dashboard (%s)", "on" if s.enabled else "off")
        if form.get("do") != "test":
            if s.enabled and s.problems():
                return f"Saved, but nothing can be sent until you {'; '.join(s.problems())}.", ""
            return ("Saved. An email goes out after each upload." if s.enabled else "Saved. Email is off."), ""
        alerts = notify.for_alerts(s)
        try:
            if s.recipients or not alerts.recipients:
                notify.send(s, self.sample_email(s))
            if alerts.recipients:
                sample = "This is only a test: nothing is wrong. Problems are sent to this address."
                notify.send(alerts, notify.alert_email(alerts, [sample], test=True))
        except notify.EmailError as ex:
            return "", f"Saved, but the test wasn't sent: {ex}."
        to = ", ".join(dict.fromkeys(s.recipients + alerts.recipients))
        log.info("test email sent to %s", to)
        return f"Saved, and a test sent to {to}.", ""

    def sample_email(self, s: notify.EmailSettings):
        """A test: the latest upload's email, or a made-up one if there hasn't been one."""
        done = [
            (rec.get("uploaded_at") or 0, name, rec)
            for name, rec in self.store().items()
            if rec.get("video_id") and rec.get("stage") == Stage.DONE.value
        ]
        if done:
            _, name, rec = max(done, key=lambda t: t[0])
            plan = plan_recording(name, self.cfg.schedule)
            at = plan.recorded_at if plan else None
            return notify.compose(
                s, title=rec.get("title") or name, video_id=rec["video_id"], recorded_at=at, test=True
            )
        at = next_service(self.cfg)
        title = make_title(self.cfg.youtube.title_template, at, self.cfg.schedule.service_weekday)
        return notify.compose(s, title=title, video_id="VIDEO_ID", recorded_at=at, test=True)

    def email_fact(self, r: dict) -> str:
        """For the recording page: whether its link has been emailed, and a button to send it (again)."""
        rec = r["rec"]
        if not rec.get("video_id") or r["stage"] not in (Stage.DONE.value, Stage.UPLOADED.value):
            return ""
        s = notify.load(self.cfg)
        if rec.get("emailed_video") == rec["video_id"]:
            v, n = (
                f"{badge('emailed', 'ok', 'sent')} {when(rec.get('emailed_at'))}",
                e(", ".join(rec.get("emailed_to") or [])),
            )
            verb = "Send again"
        elif rec.get("email_error"):
            v, n, verb = badge("email failed", "bad", "not sent"), e(rec["email_error"]), "Send now"
        else:
            v = badge("not sent", "muted")
            n = "Email was off when this was uploaded." if rec.get("uploaded_at") else ""
            verb = "Send now"
        if s.enabled:
            n += (
                ("<br>" if n else "")
                + "<form method=post action='/email-again' data-async data-reload data-busy='Sending…' "
                f"data-confirm='Click again to send' style='margin:8px 0 0'>"
                f"<input type=hidden name=name value='{e(r['name'])}'><button>{verb}</button></form>"
            )
        elif not rec.get("emailed_video"):
            n += ("<br>" if n else "") + "<a href='/system#email'>Set up email</a>"
        return f"<div class=fact><div class=k>Email</div><div class=v>{v}</div><div class=n>{n}</div></div>"

    def email_again_action(self, form: dict[str, str]) -> tuple[str, str]:
        name = form.get("name", "")
        try:
            to = email_again(self.cfg, name, notify.send)
        except (ValueError, OSError, RuntimeError) as ex:  # EmailError is a ValueError
            msg = str(ex)
            return "", msg + (": try again when it finishes" if "in progress" in msg else "")
        return f"Sent the link to {', '.join(to)}.", ""

    # -------------------------------------------------------------- actions
    def release_action(self, form: dict[str, str]) -> tuple[str, str]:
        """Returns (msg, err)."""
        name = form.get("name", "")
        try:
            trim = 0.0 if form.get("mode") == "none" else parse_trim(form.get("trim", ""))
            release(self.cfg, name, trim, via="dashboard")
        except (KeyError, ValueError, FileNotFoundError, RuntimeError) as ex:
            msg = str(ex).strip("'\"")
            if "in progress" in msg:
                msg += ": try again when it finishes"
            return "", msg
        what = f"cut at {fmt_seconds(trim)}" if trim else "with no trim"
        return f"Released {name} {what}. It renders on the next run.", ""

    def upload_blocked(self) -> str:
        """Why nothing can be uploaded, if so. Better to say now than after an hour's render."""
        missing = [f["label"] for f in files_mod.status(self.cfg) if not f["present"]]
        if missing:
            return f"Upload {', '.join(missing)} on the System page first."
        if not limits.uploads_left(self.cfg, self.store()):
            return "Today's upload limit is used up. Raise it at the top of the Recordings page."
        return ""

    def reupload_action(self, form: dict[str, str]) -> tuple[str, str]:
        name = form.get("name", "")
        blocked = self.upload_blocked()
        if blocked:
            return "", blocked
        try:
            trim = parse_trim(form.get("trim", ""))
            reupload(self.cfg, name, trim)
        except (ValueError, OSError, RuntimeError) as ex:
            msg = str(ex)
            return "", msg + (": try again when it finishes" if "in progress" in msg else "")
        _, err = self.run_now()
        if err:
            return "", f"{name} is queued for the next run, but a run couldn't be started now. {err}"
        what = f"cut at {fmt_seconds(trim)}" if trim else "with no trim"
        return f"Rendering {name} again {what}, then uploading it.", ""

    def removed_action(self, form: dict[str, str]) -> tuple[str, str]:
        try:
            mark_removed(self.cfg, form.get("name", ""), form.get("video_id", ""))
        except (ValueError, OSError, RuntimeError) as ex:
            msg = str(ex)
            return "", msg + (": try again when it finishes" if "in progress" in msg else "")
        return "Noted: the old version is gone.", ""

    def process_action(self, form: dict[str, str]) -> tuple[str, str]:
        name = form.get("name", "")
        blocked = self.upload_blocked()
        if blocked:
            return "", blocked
        try:
            request_one(self.cfg, name)
        except (ValueError, OSError, RuntimeError) as ex:
            msg = str(ex)
            return "", msg + (": try again when it finishes" if "in progress" in msg else "")
        _, err = self.run_now()
        if err:
            cancel_request(self.cfg)
            return "", err
        return f"Processing {name} only. You'll get a note here when it finishes.", ""

    def run_now(self) -> tuple[str, str]:
        try:
            r = subprocess.run(
                ["systemctl", "start", "--no-block", "--no-ask-password", SERVICE],
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as ex:
            return "", f"Could not start the uploader: {ex}"
        if r.returncode:
            return "", (
                "Could not start the uploader: "
                + (r.stderr.strip() or f"exit {r.returncode}")
                + " (see the polkit rule in deploy/50-service-upload.rules)"
            )
        return "Run requested. You'll get a note here when it finishes.", ""


def _count(rows: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        label = STAGE_STYLE[r["display"]][0]
        out[label] = out.get(label, 0) + 1
    return out


def _det_summary(det: dict) -> str:
    if det.get("found"):
        return f"pre-roll ends {fmt_seconds(det.get('end_seconds'))}, contrast {det.get('contrast', 0):.2f}"
    return "no confident match"


# ------------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "service-upload"
    app: App  # bound per server by serve()

    def log_message(self, fmt, *args):  # keep the journal quiet: requests are logged at debug
        log.debug("%s " + fmt, self.address_string(), *args)

    def _send(
        self,
        status: int,
        body: str | bytes,
        ctype: str = "text/html; charset=utf-8",
        headers: dict[str, str] | None = None,
    ) -> None:
        data = body.encode() if isinstance(body, str) else body
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        headers = headers or {}
        if "Cache-Control" not in headers:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "img-src 'self' data:; frame-ancestors 'none'; form-action 'self'",
        )
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj: dict, status: int = 200) -> None:
        self._send(status, json.dumps(obj), "application/json")

    def _redirect(self, to: str) -> None:
        self._send(HTTPStatus.SEE_OTHER, "", headers={"Location": to})

    def _authorized(self) -> bool:
        pw = self.app.password
        if not pw:
            return True
        h = self.headers.get("Authorization", "")
        if not h.startswith("Basic "):
            return False
        try:
            _, _, given = base64.b64decode(h[6:]).decode().partition(":")
        except ValueError:
            return False
        return hmac.compare_digest(given.encode(), pw.encode())

    def _same_origin(self) -> bool:
        """POSTs only from our own pages (stops other sites submitting forms with your login)."""
        site = self.headers.get("Sec-Fetch-Site")
        if site and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin") or self.headers.get("Referer")
        if not origin:
            return site == "same-origin"
        return urlsplit(origin).netloc == self.headers.get("Host")

    def _query(self) -> tuple[str, dict[str, str]]:
        u = urlsplit(self.path)
        return u.path, {k: v[-1] for k, v in parse_qs(u.query).items()}

    def _wants_json(self) -> bool:
        return "application/json" in self.headers.get("Accept", "")

    def _guard(self) -> bool:
        if self._authorized():
            return True
        self._send(
            HTTPStatus.UNAUTHORIZED,
            "Login required",
            "text/plain",
            {"WWW-Authenticate": 'Basic realm="service-upload"'},
        )
        return False

    def _not_found(self, what: str = "Not found") -> None:
        body = head(e(what), '<a href="/">← Back to the overview</a>')
        try:
            self._send(404, self.app.page(what, body))
        except Exception:
            self._send(404, what, "text/plain")

    def do_GET(self) -> None:
        if not self._guard():
            return
        path, q = self._query()
        app = self.app
        try:
            if path == "/":
                return self._send(200, app.overview(q))
            if path == "/recordings":
                return self._send(200, app.recordings_page(q))
            if path == "/recording":
                out = app.recording_page(q.get("name", ""), q)
                return self._send(200, out) if out else self._not_found("No such recording")
            if path == "/shorts":
                return self._send(200, app.shorts_page(q))
            if path == "/media":
                return self._send(200, app.media_page(q))
            if path == "/short-file":
                short_id = q.get("id", "")
                known = short_id in load_shorts(app.cfg)["shorts"]
                return self._file(shorts.file_of(app.cfg, short_id) if known else None, "video/mp4")
            if path == "/media-file":
                found = media.find(app.cfg, q.get("name", ""))
                return self._file(found, media.TYPES[found.suffix.lower()] if found else "")
            if path == "/runs":
                return self._send(200, app.runs_page(q))
            if path.startswith("/runs/") and path[6:].isdigit():
                out = app.run_page(int(path[6:]))
                return self._send(200, out) if out else self._not_found("No such run")
            if path == "/logs":
                return self._send(200, app.logs_page(q))
            if path == "/system":
                return self._send(200, app.system_page())
            if path == "/api/status":
                return self._json(app.status())
            if path in ("/favicon.svg", "/favicon.ico"):
                return self._send(200, FAVICON, "image/svg+xml", {"Cache-Control": "max-age=86400"})
            self._not_found()
        except Exception:
            log.exception("error serving %s", self.path)
            self._send(500, "Something went wrong; see journalctl -u service-upload-web.", "text/plain")

    def _upload(self, key: str, length: int) -> None:
        # Refuse before reading: the body can be large. The connection is closed after.
        self.close_connection = True
        n = files_mod.NEEDED.get(key)
        if n is None:
            return self._send(404, "Not found", "text/plain")
        if not self._guard():
            return
        if not self._same_origin():
            return self._send(403, "Cross-site request refused", "text/plain")
        if not self.app.password:
            return self._json({"ok": False, "msg": "", "err": "Set a dashboard password (WEB_PASSWORD) first."}, 403)
        if not 0 < length <= n.max_bytes:
            return self._json({"ok": False, "msg": "", "err": f"{n.label}: wrong size ({length} bytes)."}, 413)
        try:
            msg, err = self.app.upload_action(key, self.rfile, length)
        except Exception as ex:
            log.exception("error handling %s", self.path)
            msg, err = "", f"Unexpected error: {ex}"
        self._json({"ok": not err, "msg": msg, "err": err}, 200)

    def _upload_named(self, receive, length: int) -> None:
        """A finished short or a media file: ``?name=`` says what it's called."""
        self.close_connection = True
        if not self._guard():
            return
        if not self._same_origin():
            return self._send(403, "Cross-site request refused", "text/plain")
        if not self.app.password:
            return self._json({"ok": False, "msg": "", "err": "Set a dashboard password (WEB_PASSWORD) first."}, 403)
        if not 0 < length <= media.MAX_BYTES:
            return self._json({"ok": False, "msg": "", "err": "That file is empty or too large."}, 413)
        _, q = self._query()
        msg, err = "", ""
        try:
            msg = receive(q.get("name", ""), self.rfile, length)
        except ValueError as ex:
            err = f"Not added: {ex}"
        except Exception as ex:
            log.exception("error handling %s", self.path)
            err = f"Unexpected error: {ex}"
        self._json({"ok": not err, "msg": msg, "err": err}, 200)

    def _file(self, path: Path | None, ctype: str) -> None:
        """A video or image, honouring Range so the browser's player can seek."""
        if path is None or not path.is_file():
            return self._send(404, "Not found", "text/plain")
        total = path.stat().st_size
        start, end, status = 0, total - 1, 200
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            if m[1]:
                start, end = int(m[1]), min(int(m[2]) if m[2] else end, end)
            else:
                start = max(0, total - int(m[2]))
            if start > end:
                return self._send(416, "", headers={"Content-Range": f"bytes */{total}"})
            status = 206
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        self.send_header("Accept-Ranges", "bytes")
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
        self.send_header("Cache-Control", "private, no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        with suppress(ConnectionError), open(path, "rb") as fh:  # the player drops connections when seeking
            fh.seek(start)
            left = end - start + 1
            while left > 0 and (chunk := fh.read(min(64 * 1024, left))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def do_POST(self) -> None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        path, _ = self._query()
        if path == "/upload-short":
            return self._upload_named(self.app.upload_short, length)
        if path == "/upload-media":
            return self._upload_named(self.app.upload_media, length)
        if path.startswith("/upload/"):
            return self._upload(path[len("/upload/") :], length)
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            return self._send(413, "Too large", "text/plain")
        # Read the body before any refusal: closing with it unread resets the connection.
        raw = self.rfile.read(length).decode("utf-8", "replace")
        if not self._guard():
            return
        if not self._same_origin():
            return self._send(403, "Cross-site request refused", "text/plain")
        form = {k: v[-1] for k, v in parse_qs(raw).items()}
        path, _ = self._query()
        ref = urlsplit(self.headers.get("Referer", ""))
        back = ref.path + (f"?{ref.query}" if ref.query else "")
        if not back.startswith("/") or back.startswith("//"):
            back = "/"
        try:
            if path == "/release":
                msg, err = self.app.release_action(form)
            elif path == "/settle-upload":
                msg, err = self.app.settle_action(form)
            elif path == "/process":
                msg, err = self.app.process_action(form)
            elif path == "/reupload":
                msg, err = self.app.reupload_action(form)
            elif path == "/old-removed":
                msg, err = self.app.removed_action(form)
            elif path == "/email":
                msg, err = self.app.email_action(form)
            elif path == "/email-again":
                msg, err = self.app.email_again_action(form)
            elif path == "/limit":
                msg, err = self.app.limit_action(form)
            elif path == "/queue-skipped":
                msg, err = self.app.queue_action()
            elif path == "/queue":
                msg, err = self.app.queue_action(form.get("name", ""))
            elif path in ("/short", "/make-shorts", "/shorts-settings", "/media"):
                msg, err = self.app.shorts_post(path, form)
            elif path == "/run-now":
                msg, err = self.app.run_now()
            else:
                return self._send(404, "Not found", "text/plain")
        except Exception as ex:
            log.exception("error handling %s", self.path)
            msg, err = "", f"Unexpected error: {ex}"
        if self._wants_json():
            return self._json({"ok": not err, "msg": msg, "err": err})
        params = {k: v for k, v in (("msg", msg), ("err", err)) if v}
        sep = "&" if "?" in back else "?"
        self._redirect(back + (sep + urlencode(params, quote_via=quote) if params else ""))


def serve(cfg: Config, bind: str, port: int, password: str | None) -> ThreadingHTTPServer:
    handler = type("AppHandler", (Handler,), {"app": App(cfg, password)})
    return ThreadingHTTPServer((bind, port), handler)


def run_server(cfg: Config, bind: str | None = None, port: int | None = None) -> int:
    password = os.environ.get("WEB_PASSWORD") or None
    bind, port = bind or cfg.dashboard.bind, port or cfg.dashboard.port
    server = serve(cfg, bind, port, password)
    if not password:
        log.warning("WEB_PASSWORD is not set: anyone who can reach port %d can release held recordings", port)
    log.info("Dashboard listening on http://%s:%d/", bind, port)
    with suppress(KeyboardInterrupt):
        server.serve_forever()
    return 0
