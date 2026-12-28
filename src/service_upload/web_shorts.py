"""The dashboard's Shorts and Media pages.

Everything here that changes anything needs a dashboard password: publishing
is what puts a video on the channel.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import replace
from urllib.parse import quote, urlencode

from . import limits, media, shorts
from . import shorts_store as st
from .state import Stage, StateStore
from .web_common import badge, e, empty, flash, fmt_clock, head, icon, parse_trim, rec_url, size, studio_url, when

log = logging.getLogger("service_upload.web")

MAKE_SERVICE, PUBLISH_SERVICE = "service-upload-shorts.service", "service-upload-publish.service"
SHORT_STATUS = {  # status -> (label, badge class)
    "making": ("rendering", "info"),
    "render": ("waiting to render", "info"),
    "draft": ("to review", "warn"),
    "approved": ("publishing soon", "info"),
    "publishing": ("publishing", "info"),
    "published": ("published", "ok"),
    "failed": ("couldn't render", "bad"),
}
JOB_STATUS = {"queued": ("queued", "info"), "working": ("working", "info"), "failed": ("failed", "bad")}
FRAMING = {"follow": "Follow the speaker", "left": "Left", "center": "Centre", "right": "Right"}
NEEDS_PASSWORD = (
    "Shorts and media are read-only until the dashboard has a password, since publishing puts videos on the channel. "
    "Put WEB_PASSWORD=… in /etc/service-upload/env, then systemctl restart service-upload-web."
)


def start_unit(unit: str) -> str:
    """Start one of the shorts jobs now; returns why not, if it couldn't (its timer will get to it anyway)."""
    try:
        r = subprocess.run(
            ["systemctl", "start", "--no-block", "--no-ask-password", unit], capture_output=True, text=True, timeout=15
        )
    except (OSError, subprocess.SubprocessError) as ex:
        return str(ex)
    return "" if not r.returncode else r.stderr.strip() or f"exit {r.returncode}"


def _button(label: str, do: str, cls: str = "", confirm: str = "") -> str:
    attr = f' data-confirm="{e(confirm)}"' if confirm else ""
    return f'<button name=do value="{do}" class="{cls}"{attr}>{label}</button>'


class ShortsPages:
    """Mixed into :class:`service_upload.web.App`."""

    def pending_shorts(self) -> int:
        try:
            return sum(1 for s in st.load(self.cfg)["shorts"].values() if s["status"] == "draft")
        except (OSError, ValueError):
            return 0

    def shorts_queue(self) -> list[dict]:
        """Shorts work that's under way or waiting its turn, for the Overview's queue: what's
        furthest along first, then recordings still to be made into shorts, oldest request first.

        Drafts aren't in it: they wait for a person, not for a job.
        """
        try:
            data = st.load(self.cfg)
        except (OSError, ValueError):
            return []
        full = not limits.uploads_left(self.cfg, StateStore(self.cfg.paths.state_file))
        notes = {
            "publishing": "Uploading to YouTube now.",
            "approved": "Approved, but today's upload limit is used up: continues after midnight."
            if full
            else "Approved: uploads on the next publishing run.",
            "making": "Rendering now, or next in line.",
            "render": "Waiting to be rendered again.",
        }
        out = []
        for status, note in notes.items():
            picked = [(i, s) for i, s in data["shorts"].items() if s["status"] == status]
            for short_id, s in sorted(picked, key=lambda kv: kv[1].get("created", 0)):
                file = shorts.file_of(self.cfg, short_id)
                service = s["source"] == "service"
                out.append(
                    {
                        "title": s["title"],
                        "href": "/shorts",
                        "status": SHORT_STATUS[status],
                        "note": note + (f" From {s['recording']}." if service else ""),
                        "ts": s.get("created"),
                        "clip": f"{fmt_clock(s['start'])} to {fmt_clock(s['end'])}" if service else "",
                        "size": file.stat().st_size if file.is_file() else None,
                    }
                )
        rendering = {s.get("recording") for s in data["shorts"].values() if s["status"] == "making"}
        has_key = bool(st.load_settings(self.cfg).key)
        for status in ("working", "queued"):
            picked = [(n, j) for n, j in data["jobs"].items() if j["status"] == status]
            for name, job in sorted(picked, key=lambda kv: kv[1].get("queued_at", 0)):
                if status == "working" and name in rendering:
                    continue  # its shorts are listed themselves by now
                if status == "working":
                    note = "Transcribing the service and choosing clips."
                elif not has_key:
                    note = "Waiting for an Anthropic API key: add one on the Shorts page."
                elif job.get("error"):
                    note = f"Failed, will be tried again: {job['error']}"
                else:
                    note = "Clips are chosen on the next shorts run."
                out.append(
                    {
                        "title": f"Make shorts from {name}",
                        "href": rec_url(name),
                        "status": JOB_STATUS[status],
                        "note": note,
                        "ts": job.get("queued_at"),
                        "clip": "",
                        "size": None,
                    }
                )
        return out

    # ---------------------------------------------------------------- pages
    def make_button(self, r: dict, jobs: dict) -> str:
        """ "Make shorts" for an uploaded recording that's still in the watch folder."""
        if not self.password or r["stage"] != Stage.DONE.value or not r.get("file"):
            return ""
        job = jobs.get(r["name"], {}).get("status")
        if job in ("queued", "working"):
            return f"<a href=/shorts>Shorts {e(job)}</a>"
        confirm = "Click again: replaces unapproved drafts" if job else "Click again to make shorts"
        return (
            '<form method=post action="/make-shorts" data-async data-reload data-busy="Queueing…" '
            f'data-confirm="{confirm}"><input type=hidden name=name value="{e(r["name"])}">'
            f"<button class=ghost>{'Make shorts again' if job else 'Make shorts'}</button></form>"
        )

    def short_card(self, short_id: str, s: dict) -> str:
        label, cls = SHORT_STATUS.get(s["status"], (s["status"], "muted"))
        video = ""
        if shorts.file_of(self.cfg, short_id).is_file() and s.get("sha256"):
            query = urlencode({"id": short_id, "v": s["sha256"][:12]})
            video = f"<video controls preload=metadata playsinline src='/short-file?{query}'></video>"
        source = (
            f"From <a href='{e(rec_url(s['recording']))}'>{e(s['recording'])}</a> at {fmt_clock(s['start'])}, "
            f"{s['end'] - s['start']:.0f}s"
            if s["source"] == "service"
            else f"Added: {e(s.get('name'))}"
        )
        notes = f"<div class=note>Why: {e(s['reason'])}</div>" if s.get("reason") else ""
        if s.get("error"):
            notes += f"<div class='alert'>{icon('alert')}<div>{e(s['error'])}</div></div>"
        hidden = f'<input type=hidden name=id value="{e(short_id)}">'
        form = '<form method=post action="/short" data-async data-reload data-busy="Saving…">' + hidden
        body = ""
        if s["status"] in shorts.EDITABLE and self.password:
            buttons = [_button("Save text", "save")]
            if s["status"] == "draft":
                buttons.insert(0, _button("Publish", "publish", "primary", "Click again: publish publicly"))
            buttons.append(_button("Delete", "delete", "ghost", "Click again to delete"))
            body = (
                f"{form}<input type=hidden name=sha value='{e(s.get('sha256'))}'>"
                f'<input name=title maxlength=100 required aria-label=Title value="{e(s["title"])}">'
                f"<textarea name=description rows=4 aria-label=Description>{e(s.get('description'))}</textarea>"
                f"<div class=acts>{''.join(buttons)}</div></form>"
            )
            if s["source"] == "service":
                options = "".join(
                    f"<option value={k}{' selected' if k == s.get('framing', 'follow') else ''}>{v}</option>"
                    for k, v in FRAMING.items()
                )
                body += (
                    f"<details><summary>Change the cut or the framing</summary>{form}<div class=trim>"
                    f"<label>Start<input name=start value='{fmt_clock(s['start'])}' required></label>"
                    f"<label>End<input name=end value='{fmt_clock(s['end'])}' required></label>"
                    f"<label>Framing<select name=framing>{options}</select></label>"
                    f"<label>Nudge %<input type=number name=nudge min=-50 max=50 value={round(s.get('nudge', 0) * 100)} "
                    "title='Move the crop left (negative) or right'></label></div>"
                    f"<div class=acts>{_button('Render again', 'adjust')}</div></form></details>"
                )
        else:
            body = f"<b>{e(s['title'])}</b><div class=note>{e(s.get('description'))}</div>"
            if s["status"] == "approved" and self.password:
                body += f"{form}<div class=acts>{_button('Cancel publishing', 'cancel')}</div></form>"
            if s.get("video_id"):
                body += (
                    f"<div class=note>Published {when(s.get('uploaded_at'))} · "
                    f"<a href='{e(studio_url(s['video_id']))}' target=_blank rel=noopener>Open in YouTube Studio</a></div>"
                )
        return (
            f"<div class='fc short'>{video}<div class=fc-top><span class=meta>{source}</span>{badge(label, cls)}</div>"
            f"{notes}{body}</div>"
        )

    def shorts_page(self, q: dict) -> str:
        data, settings = st.load(self.cfg), st.load_settings(self.cfg)
        items = sorted(data["shorts"].items(), key=lambda kv: kv[1].get("created", 0), reverse=True)
        body = [flash(q), head("Shorts", "Vertical clips. Nothing is published until you press Publish on it.")]
        if not self.password:
            body.append(f"<div class='alert warn'>{icon('alert')}<div>{e(NEEDS_PASSWORD)}</div></div>")
        elif not settings.key:
            body.append(
                f"<div class='alert warn'>{icon('alert')}<div><b>No Anthropic API key yet.</b> Add one under "
                "<a href='#settings'>Settings</a> to have shorts made from services.</div></div>"
            )
        jobs = [(n, j) for n, j in data["jobs"].items() if j["status"] in JOB_STATUS]
        if jobs:
            body.append(
                "<div class=panel><table><tbody>"
                + "".join(
                    f"<tr><td><a href='{e(rec_url(n))}'>{e(n)}</a></td><td>{badge(j['status'], JOB_STATUS[j['status']][1])}"
                    f"</td><td class=note>{e(j.get('error'))}</td></tr>"
                    for n, j in sorted(jobs)
                )
                + "</tbody></table></div>"
            )
        if self.password:
            body.append(
                "<div class='panel limit'><div><b>Add a finished short</b><div class=s>A vertical mp4, up to 3 "
                "minutes. It's published exactly as it is, once you've approved it here.</div></div>"
                f"<div class=acts>{self.upload_control('/upload-short', 'Add short…', '.mp4,video/mp4')}</div></div>"
            )
        for title, wanted in (
            ("To review", ("draft", "failed")),
            ("On the way", ("making", "render", "approved", "publishing")),
            ("Published", ("published",)),
        ):
            picked = [(i, s) for i, s in items if s["status"] in wanted]
            if picked:
                body.append(f"<h2>{title} · {len(picked)}</h2><div class='files shorts'>")
                body += [self.short_card(i, s) for i, s in picked]
                body.append("</div>")
        if not items:
            body.append(empty("No shorts yet. New services get drafts on their own once a key is set.", False))
        if self.password:
            body.append(self.shorts_settings_form(settings))
        return self.page("Shorts", "".join(body), "/shorts")

    def shorts_settings_form(self, s: st.Settings) -> str:
        files = media.listing(self.cfg)

        def choose(name: str, current: str, kinds: tuple[str, ...], none: str) -> str:
            options = [f"<option value=''>{none}</option>"] + [
                f'<option value="{e(f["name"])}"{" selected" if f["name"] == current else ""}>{e(f["name"])}</option>'
                for f in files
                if f["kind"] in kinds
            ]
            return f"<select name={name}>{''.join(options)}</select>"

        key_hint = "Saved. Leave blank to keep it." if s.api_key else "From console.anthropic.com; billed per use."
        return (
            "<h2 id=settings>Settings</h2><form class='panel form' method=post action='/shorts-settings' data-async "
            "data-reload data-busy='Saving…'>"
            f"<label>Anthropic API key</label><div><input type=password name=api_key autocomplete=off>"
            f"<div class=hint>{key_hint} Only the transcript text of a service is sent.</div></div>"
            f"<label>New services</label><label class=check><input type=checkbox name=auto value=1"
            f"{' checked' if s.auto else ''}>Make shorts from every new upload</label>"
            f"<label>Shorts per service</label><div><input type=number name=per_service min=1 max=10 "
            f"value={s.per_service}></div>"
            f'<label>Ending card title</label><div><input name=card_title value="{e(s.card_title)}"></div>'
            f"<label>Ending card text</label><div><textarea name=card_lines rows=3>{e(s.card_lines)}</textarea></div>"
            f"<label>Or use as ending card</label><div>{choose('card_media', s.card_media, ('image', 'video'), 'The text above')}"
            "<div class=hint>An image or clip from the Media page. A clip is cut off after 10 seconds.</div></div>"
            f"<label>Logo</label><div>{choose('logo', s.logo, ('image',), 'None')}"
            "<div class=hint>Shown in the top right corner.</div></div>"
            f"<label>Add to descriptions</label><div><textarea name=links rows=2>{e(s.links)}</textarea></div>"
            "<div class=acts><button class=primary>Save settings</button></div>"
            "<div class='full hint'>Changes apply to shorts rendered from now on.</div></form>"
        )

    def media_page(self, q: dict) -> str:
        files = media.listing(self.cfg)
        folder = e(st.media_dir(self.cfg).as_posix())
        upload = self.upload_control("/upload-media", "Add file…", ".mp4,.mov,.m4v,.png,.jpg,.jpeg")
        body = [
            flash(q),
            head(
                "Media",
                f"Ending cards, logos and other clips, kept in <span class=path>{folder}</span>.",
                upload if self.password else "",
            ),
        ]
        if not self.password:
            body.append(f"<div class='alert warn'>{icon('alert')}<div>{e(NEEDS_PASSWORD)}</div></div>")
        if not files:
            body.append(empty("Nothing here yet. Add files here, or copy them into the folder.", False))
        else:
            body.append('<div class="files shorts">')
            for f in files:
                url = "/media-file?name=" + quote(f["name"])
                preview = (
                    f"<img src='{url}' alt='' loading=lazy>"
                    if f["kind"] == "image"
                    else f"<video controls preload=metadata playsinline src='{url}'></video>"
                )
                acts = ""
                if self.password:
                    use = ""
                    if f["path"].suffix.lower() == ".mp4":
                        use = _button("Use as a short", "short")
                    acts = (
                        "<form method=post action='/media' data-async data-reload data-busy='Working…'>"
                        f'<input type=hidden name=name value="{e(f["name"])}"><div class=acts>{use}'
                        f"{_button('Delete', 'delete', 'ghost', 'Click again to delete')}</div></form>"
                    )
                body.append(
                    f"<div class='fc short'>{preview}<b class=fname>{e(f['name'])}</b>"
                    f"<span class=meta>{size(f['size'])} · {when(f['mtime'])}</span>{acts}</div>"
                )
            body.append("</div>")
        return self.page("Media", "".join(body), "/media")

    def upload_control(self, action: str, verb: str, accept: str) -> str:
        return (
            f"<form method=post action='{action}' data-upload data-named data-max={media.MAX_BYTES} "
            f"data-label='this page'><label class='btn pick'>{icon('upload')}<span class=t>{verb}</span>"
            f"<input type=file accept='{e(accept)}' aria-label='{e(verb)}'></label></form>"
        )

    # -------------------------------------------------------------- actions
    def shorts_post(self, path: str, form: dict[str, str]) -> tuple[str, str]:
        if not self.password:
            return "", "Set a dashboard password (WEB_PASSWORD) first."
        action = {
            "/short": self.short_action,
            "/make-shorts": self.make_shorts_action,
            "/shorts-settings": self.settings_action,
            "/media": self.media_action,
        }[path]
        try:
            return action(form)
        except (ValueError, OSError, RuntimeError) as ex:
            return "", str(ex)

    def _go(self, unit: str, done: str, later: str) -> tuple[str, str]:
        why = start_unit(unit)
        if why:
            log.warning("could not start %s: %s", unit, why)
            return f"{done} {later}", ""
        return done, ""

    def make_shorts_action(self, form: dict[str, str]) -> tuple[str, str]:
        name = form.get("name", "")
        shorts.request(self.cfg, name)
        if not st.load_settings(self.cfg).key:
            return f"Queued {name}. It waits for an Anthropic API key: add one on the Shorts page.", ""
        return self._go(
            MAKE_SERVICE,
            f"Making shorts from {name}. This can take an hour or more.",
            "It starts with the job's next timer run.",
        )

    def short_action(self, form: dict[str, str]) -> tuple[str, str]:
        short_id, do = form.get("id", ""), form.get("do", "")
        title, description = form.get("title", ""), form.get("description", "")
        later = "It happens within a few minutes."
        if do == "save":
            shorts.save(self.cfg, short_id, title, description)
            return "Saved.", ""
        if do == "publish":
            shorts.approve(self.cfg, short_id, title, description, form.get("sha", ""))
            return self._go(PUBLISH_SERVICE, "Approved: publishing now.", later)
        if do == "cancel":
            shorts.unapprove(self.cfg, short_id)
            return "Cancelled. It's a draft again.", ""
        if do == "delete":
            shorts.delete(self.cfg, short_id)
            return "Deleted.", ""
        if do == "adjust":
            nudge = float(form.get("nudge") or 0) / 100
            start, end = parse_trim(form.get("start", "")), parse_trim(form.get("end", ""))
            shorts.adjust(self.cfg, short_id, start, end, form.get("framing", "follow"), nudge)
            return self._go(PUBLISH_SERVICE, "Rendering it again. Reload in a few minutes.", later)
        raise shorts.ShortError("unknown action")

    def settings_action(self, form: dict[str, str]) -> tuple[str, str]:
        current = st.load_settings(self.cfg)
        count = int(form.get("per_service") or current.per_service)
        if not 1 <= count <= 10:
            return "", "Shorts per service must be from 1 to 10."
        for field in ("card_media", "logo"):
            if form.get(field) and media.find(self.cfg, form[field]) is None:
                return "", f"{form[field]} isn't in the media folder."
        st.save_settings(
            self.cfg,
            replace(
                current,
                api_key=form.get("api_key", "").strip() or current.api_key,
                auto=bool(form.get("auto")),
                per_service=count,
                card_title=form.get("card_title", "").strip(),
                card_lines=form.get("card_lines", "").replace("\r\n", "\n").strip(),
                card_media=form.get("card_media", ""),
                logo=form.get("logo", ""),
                links=form.get("links", "").replace("\r\n", "\n").strip(),
            ),
        )
        return "Saved the shorts settings.", ""

    def media_action(self, form: dict[str, str]) -> tuple[str, str]:
        name, do = form.get("name", ""), form.get("do", "")
        path = media.find(self.cfg, name)
        if path is None:
            return "", "That file is no longer in the media folder."
        if do == "delete":
            settings = st.load_settings(self.cfg)
            if name in (settings.card_media, settings.logo):
                return "", f"{name} is in use: change the shorts settings first."
            path.unlink()
            return f"Deleted {name}.", ""
        with open(path, "rb") as src:
            shorts.add_finished(self.cfg, name, src, path.stat().st_size)
        return f"{name} is on the Shorts page, ready to review.", ""

    def upload_short(self, name: str, src, length: int) -> str:
        shorts.add_finished(self.cfg, name, src, length)
        return "Added. Watch it, edit the title, then publish."

    def upload_media(self, name: str, src, length: int) -> str:
        return f"Added {media.add(self.cfg, name, src, length)}."
