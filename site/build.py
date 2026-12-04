#!/usr/bin/env python3
"""Build the static project site into ``site/_site``.

Fills ``{{ key }}`` placeholders in ``site/src/*.html`` from ``site.json`` and
wraps each page in ``src/_layout.html``. Refuses to build while any value
still starts with "TODO": these pages are legal text that Google reviews,
so they must never go out with placeholder names or addresses.

    python site/build.py                   # -> site/_site/
    python site/build.py --out /tmp/site   # elsewhere
"""

from __future__ import annotations

import argparse
import html
import json
import re
import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "src"
TOKEN = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")
TITLE = re.compile(r"\A<!--\s*title:\s*(.+?)\s*-->\s*\n")
CONTENT_MARKER = "<!--CONTENT-->"
REQUIRED = ("org_name", "app_name", "contact_email", "site_url", "jurisdiction", "effective_date")


class BuildError(Exception):
    pass


def load_values(config: Path, allow_todo: bool = False) -> dict[str, str]:
    values = json.loads(config.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED if not str(values.get(k, "")).strip()]
    if missing:
        raise BuildError(f"{config.name}: missing {', '.join(missing)}")
    todo = [k for k, v in values.items() if str(v).strip().upper().startswith("TODO")]
    if todo and not allow_todo:
        raise BuildError(f"{config.name}: fill in {', '.join(todo)} before building")
    values["site_url"] = str(values["site_url"]).rstrip("/")
    escaped = {k: html.escape(str(v)) for k, v in values.items()}
    # Google Search Console ownership tag, only when a token is configured.
    token = escaped.get("google_site_verification", "").strip()
    escaped["verification_meta"] = f'<meta name="google-site-verification" content="{token}">' if token else ""
    return escaped


def fill(text: str, values: dict[str, str], where: str) -> str:
    def sub(m: re.Match) -> str:
        key = m.group(1)
        if key not in values:
            raise BuildError(f"{where}: unknown placeholder {{{{ {key} }}}}")
        return values[key]

    return TOKEN.sub(sub, text)


def build(config: Path, out: Path, allow_todo: bool = False) -> list[Path]:
    values = load_values(config, allow_todo)
    layout = (SRC / "_layout.html").read_text(encoding="utf-8")
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    written = []
    for page in sorted(SRC.glob("*.html")):
        if page.name.startswith("_"):
            continue
        raw = page.read_text(encoding="utf-8")
        m = TITLE.match(raw)
        if not m:
            raise BuildError(f"{page.name}: first line must be <!-- title: ... -->")
        body = fill(raw[m.end() :], values, page.name)
        shell = fill(layout, {**values, "title": html.escape(m.group(1)), "page": page.stem}, "_layout.html")
        target = out / page.name
        target.write_text(shell.replace(CONTENT_MARKER, body), encoding="utf-8")
        written.append(target)
    for asset in SRC.iterdir():
        if asset.suffix != ".html":
            shutil.copy2(asset, out / asset.name)
    if values.get("custom_domain"):
        (out / "CNAME").write_text(html.unescape(values["custom_domain"]) + "\n", encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", type=Path, default=HERE / "site.json")
    ap.add_argument("--out", type=Path, default=HERE / "_site")
    ap.add_argument("--draft", action="store_true", help="allow TODO values (local preview only; never deploy)")
    args = ap.parse_args(argv)
    try:
        pages = build(args.config, args.out, allow_todo=args.draft)
    except BuildError as exc:
        print(f"build failed: {exc}", file=sys.stderr)
        return 1
    print(f"built {len(pages)} pages into {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
