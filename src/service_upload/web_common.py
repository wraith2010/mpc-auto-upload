"""Small HTML helpers shared by the dashboard's modules."""

from __future__ import annotations

import html
import re
import time
from urllib.parse import quote, urlencode


def e(v) -> str:
    return "" if v is None else html.escape(str(v), quote=True)


def when(ts: float | None) -> str:
    """A timestamp the page's script turns into local time + 'x min ago'."""
    if not ts:
        return "<span class=dim>–</span>"
    return f'<time data-ts="{ts:.0f}">{time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))}</time>'


def size(n: int | None) -> str:
    if not n:
        return "–"
    if n >= 1 << 40:
        return f"{n / (1 << 40):.2f} TB"
    if n >= 1 << 30:
        return f"{n / (1 << 30):.1f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.0f} MB"
    return f"{n / 1024:.0f} KB"


def studio_url(video_id: str) -> str:
    return f"https://studio.youtube.com/video/{quote(video_id)}/edit"


def parse_trim(text: str) -> float:
    """'13:58' -> 838, '1:02:05' -> 3725, '838' -> 838."""
    text = text.strip()
    if not re.fullmatch(r"\d+(\.\d+)?|\d+:\d{1,2}(:\d{1,2})?(\.\d+)?", text):
        raise ValueError(f"'{text}' isn't a time: use seconds (838) or minutes:seconds (13:58)")
    parts = [float(p) for p in text.split(":")]
    secs = 0.0
    for p in parts:
        secs = secs * 60 + p
    return secs


def rec_url(name: str) -> str:
    return "/recording?" + urlencode({"name": name}, quote_via=quote)


EVENT_CLASS = {
    "new": "info",
    "held": "warn",
    "rendered": "info",
    "uploaded": "ok",
    "done": "muted",
    "error": "bad",
    "released": "info",
    "reupload": "info",
    "skipped": "muted",
    "emailed": "ok",
    "email failed": "bad",
}


def badge(text: str, cls: str | None = None, label: str | None = None) -> str:
    return f'<span class="badge {cls or EVENT_CLASS.get(text, "muted")}">{e(label or text)}</span>'


def fmt_clock(seconds: float) -> str:
    """838.4 -> '13:58.4': to the tenth of a second, as short cuts need."""
    tenths = round(seconds * 10)
    h, rem = divmod(tenths, 36000)
    m, s = divmod(rem, 600)
    clock = f"{m:02d}:{s / 10:04.1f}" if h else f"{m}:{s / 10:04.1f}"
    return f"{h}:{clock}" if h else clock


# -------------------------------------------------------------------- icons
def icon(name: str, cls: str = "ic") -> str:
    paths = {
        "overview": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/>'
        '<rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
        "video": '<rect x="2" y="6" width="14" height="12" rx="2"/><path d="m16 10 6-3v10l-6-3"/>',
        "runs": '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
        "logs": '<path d="M4 6h16M4 12h16M4 18h10"/>',
        "system": '<rect x="3" y="4" width="18" height="7" rx="1.5"/><rect x="3" y="13" width="18" height="7" rx="1.5"/>'
        '<path d="M7 7.5h.01M7 16.5h.01"/>',
        "upload": '<path d="M12 16V4M7 9l5-5 5 5"/><path d="M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3"/>',
        "calendar": '<rect x="3" y="5" width="18" height="16" rx="2"/><path d="M3 10h18M8 3v4M16 3v4"/>',
        "wave": '<path d="M2 12h2l2-6 3 12 3-9 2 6 2-3h6"/>',
        "pending": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
        "play": '<path d="M7 4.5v15l12-7.5z" fill="currentColor"/>',
        "check": '<path d="M20 6 9 17l-5-5"/>',
        "alert": '<path d="M12 9v4M12 17h.01"/><path d="M10.3 3.9 1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9'
        'a2 2 0 0 0-3.4 0z"/>',
        "arrow": '<path d="M5 12h14M13 6l6 6-6 6"/>',
        "retry": '<path d="M3 12a9 9 0 0 1 15.5-6.2L21 8"/><path d="M21 3v5h-5"/>'
        '<path d="M21 12a9 9 0 0 1-15.5 6.2L3 16"/><path d="M3 21v-5h5"/>',
        "terminal": '<path d="m4 17 6-6-6-6M12 19h8"/>',
        "short": '<rect x="7" y="2" width="10" height="20" rx="2.5"/><path d="m11 9 4 3-4 3z"/>',
        "media": '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="9" cy="10" r="1.6"/><path d="m4 18 5-5 4 4 3-3 4 4"/>',
        "external": '<path d="M14 4h6v6M20 4l-9 9"/><path d="M19 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V6a1 1 0 0 1 1-1h5"/>',
    }
    return (
        f'<svg class="{cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" '
        f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{paths[name]}</svg>'
    )


def flash(q: dict[str, str]) -> str:
    out = ""
    if q.get("msg"):
        out += f"<div hidden data-flash=ok>{e(q['msg'])}</div>"
    if q.get("err"):
        out += f"<div hidden data-flash=bad>{e(q['err'])}</div>"
    return out


def empty(text: str, ok: bool = True, small: bool = False) -> str:
    ic = icon("check") if ok else ""
    return f'<div class="empty{" small" if small else ""}">{ic}<div>{text}</div></div>'


def head(title: str, sub: str = "", right: str = "") -> str:
    subp = f"<p class=sub>{sub}</p>" if sub else ""
    return f"<div class=head><div><h1>{title}</h1>{subp}</div><div class=toolbar>{right}</div></div>"
