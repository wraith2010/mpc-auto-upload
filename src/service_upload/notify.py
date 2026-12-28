"""Email when a service goes up on YouTube, so its link makes it into the eblast.

Set up from the dashboard's System page, not the config file: the settings
(SMTP server, sign-in, who to tell, the wording) live in ``email.json`` next to
the state file, written 0600 because it holds the SMTP password.

The distribution list only hears about full services going up. The admin gets a
copy of that, and is the only one told about problems (see ``alerts.py``).

One email goes to everyone on the list after each upload, a re-upload included
(its link is new). A failure to send never holds up or undoes an upload: it's
logged, recorded on the recording, and the dashboard can send it again.
"""

from __future__ import annotations

import json
import os
import re
import smtplib
import ssl
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import datetime
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path

from .config import Config

SECURITY = ("starttls", "ssl", "none")
TIMEOUT = 30

DEFAULT_SUBJECT = "New on YouTube: {title}"
DEFAULT_BODY = """\
Hello,

{title} is now on YouTube:

{link}

Please include this link in this week's eblast.

Thank you!

(Sent automatically by the MPC Service Uploader.)"""
REPLACES = (
    "\n\nThis replaces the link sent earlier ({old_link}), which is being taken down. "
    "If that one is already in an eblast or on the website, please swap in the new link."
)
FIELDS = "{title} {link} {long_date} {iso_date}"

# Loose on purpose: catches typos like a missing @, not every invalid address.
ADDRESS_RE = re.compile(r"^[^@\s<>,;]+@[^@\s<>,;]+\.[^@\s<>,;]+$")


class EmailError(ValueError):
    pass


@dataclass(frozen=True)
class EmailSettings:
    enabled: bool = False
    recipients: tuple[str, ...] = ()
    admin: str = ""  # copied on the above, and told about problems even with ``enabled`` off
    sender: str = ""
    smtp_host: str = ""
    smtp_port: int = 587
    security: str = "starttls"
    username: str = ""
    password: str = field(default="", repr=False)
    subject: str = ""  # blank: DEFAULT_SUBJECT
    body: str = ""  # blank: DEFAULT_BODY

    @property
    def ready(self) -> bool:
        """Turned on and complete enough to try sending."""
        return self.enabled and not self.problems()

    @property
    def copy_to(self) -> str:
        """The admin, unless they're on the list already."""
        return "" if self.admin.lower() in (a.lower() for a in self.recipients) else self.admin

    @property
    def everyone(self) -> tuple[str, ...]:
        return self.recipients + ((self.copy_to,) if self.copy_to else ())

    def problems(self) -> list[str]:
        out = []
        if not self.everyone:
            out.append("add at least one address to send to")
        if not self.smtp_host:
            out.append("fill in the mail server")
        if not self.sender:
            out.append("fill in the From address")
        return out


def settings_file(cfg: Config) -> Path:
    return cfg.paths.state_file.with_name("email.json")


def load(cfg: Config) -> EmailSettings:
    """The saved settings; defaults (off) if there are none or they can't be read."""
    try:
        raw = json.loads(settings_file(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return EmailSettings()
    if not isinstance(raw, dict):
        return EmailSettings()
    known = {f.name for f in fields(EmailSettings)}
    data = {k: v for k, v in raw.items() if k in known}
    data["recipients"] = tuple(data.get("recipients") or ())
    try:
        data["smtp_port"] = int(data.get("smtp_port", 587))
        return EmailSettings(**data)
    except (TypeError, ValueError):
        return EmailSettings()


def save(cfg: Config, s: EmailSettings) -> None:
    path = settings_file(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(asdict(s), fh, indent=2)
    os.chmod(tmp, 0o600)  # in case it already existed with looser permissions
    tmp.replace(path)


def parse_addresses(text: str) -> tuple[str, ...]:
    """Addresses separated by commas, semicolons or new lines; duplicates dropped."""
    out: list[str] = []
    for part in re.split(r"[,;\n]", text):
        addr = parseaddr(part.strip())[1] if "<" in part else part.strip()
        if not addr:
            continue
        if not ADDRESS_RE.match(addr):
            raise EmailError(f"{part.strip()!r} doesn't look like an email address")
        if addr.lower() not in (a.lower() for a in out):
            out.append(addr)
    return tuple(out)


def from_form(form: dict[str, str], current: EmailSettings) -> EmailSettings:
    """New settings from the dashboard's form. A blank password keeps the saved one."""
    try:
        port = int(form.get("smtp_port", "").strip() or 587)
    except ValueError:
        raise EmailError("the port must be a number, such as 587") from None
    if not 0 < port < 65536:
        raise EmailError("the port must be from 1 to 65535")
    security = form.get("security", "starttls")
    if security not in SECURITY:
        raise EmailError(f"unknown security setting {security!r}")
    sender = form.get("sender", "").strip()
    if sender and not ADDRESS_RE.match(parseaddr(sender)[1] or sender):
        raise EmailError(f"the From address {sender!r} doesn't look like an email address")
    admin = parse_addresses(form.get("admin", ""))
    if len(admin) > 1:
        raise EmailError("the admin email must be a single address")
    subject = form.get("subject", "").strip()
    body = form.get("body", "").replace("\r\n", "\n").strip()
    for label, text in (("subject", subject), ("message", body)):
        try:
            text.format(**_fields("t", "https://youtu.be/x", datetime(2026, 1, 4)))
        except (KeyError, IndexError, ValueError) as ex:
            raise EmailError(f"the {label} has a {{field}} that isn't one of {FIELDS} ({ex})") from None
    password = form.get("password", "")
    if form.get("clear_password"):
        password = ""
    elif not password:
        password = current.password
    return EmailSettings(
        enabled=bool(form.get("enabled")),
        recipients=parse_addresses(form.get("recipients", "")),
        admin=admin[0] if admin else "",
        sender=sender,
        smtp_host=form.get("smtp_host", "").strip(),
        smtp_port=port,
        security=security,
        username=form.get("username", "").strip(),
        password=password,
        # The defaults are stored as blank, so improving them reaches everyone who hasn't changed them.
        subject="" if subject == DEFAULT_SUBJECT else subject,
        body="" if body == DEFAULT_BODY.strip() else body,
    )


def watch_url(video_id: str) -> str:
    return f"https://youtu.be/{video_id}"


def _fields(title: str, link: str, recorded_at: datetime | None) -> dict[str, str]:
    at = recorded_at
    return {
        "title": title,
        "link": link,
        "long_date": f"{at:%B} {at.day}, {at:%Y}" if at else "",
        "iso_date": f"{at:%Y-%m-%d}" if at else "",
    }


def compose(
    s: EmailSettings,
    *,
    title: str,
    video_id: str,
    recorded_at: datetime | None = None,
    replaces: str | None = None,
    test: bool = False,
) -> EmailMessage:
    values = _fields(title, watch_url(video_id), recorded_at)
    subject = (s.subject or DEFAULT_SUBJECT).format(**values)
    body = (s.body or DEFAULT_BODY).format(**values)
    if replaces:
        body += REPLACES.format(old_link=watch_url(replaces))
    if test:
        subject = "[Test] " + subject
        body = (
            "This is a test from the Service Uploader's System page. When a service is uploaded, an email like the "
            "one below goes to everyone on the list.\n\n" + "-" * 40 + "\n\n" + body
        )
    return _message(s, subject, body)


def _message(s: EmailSettings, subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject.replace("\n", " ")
    msg["From"] = s.sender
    msg["To"] = ", ".join(s.recipients) or s.admin
    if s.recipients and s.copy_to:
        msg["Cc"] = s.copy_to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=(parseaddr(s.sender)[1] or s.sender).rpartition("@")[2] or None)
    msg.set_content(body + "\n")
    return msg


# Looked up when sending, so tests can swap in a fake server.
SMTP = smtplib.SMTP
SMTP_SSL = smtplib.SMTP_SSL


def send(s: EmailSettings, msg: EmailMessage) -> None:
    """Send ``msg`` with the settings' server. Raises EmailError with a readable reason."""
    problems = s.problems()
    if problems:
        raise EmailError("email isn't set up: " + "; ".join(problems))
    try:
        if s.security == "ssl":
            server = SMTP_SSL(s.smtp_host, s.smtp_port, timeout=TIMEOUT, context=ssl.create_default_context())
        else:
            server = SMTP(s.smtp_host, s.smtp_port, timeout=TIMEOUT)
        with server:
            if s.security == "starttls":
                server.starttls(context=ssl.create_default_context())
            if s.username:
                server.login(s.username, s.password)
            refused = server.send_message(msg)
    except smtplib.SMTPAuthenticationError as ex:
        raise EmailError(
            f"the mail server refused the sign-in ({ex.smtp_code}). For Gmail, use an app password, "
            "not the account password"
        ) from ex
    except smtplib.SMTPRecipientsRefused as ex:
        raise EmailError(f"the mail server refused {', '.join(ex.recipients)}") from ex
    except (smtplib.SMTPException, OSError) as ex:
        raise EmailError(f"couldn't send through {s.smtp_host}:{s.smtp_port}: {ex}") from ex
    if refused:  # smtplib only raises when nobody at all was accepted
        raise EmailError(f"the mail server refused {', '.join(refused)}; everyone else was sent it")


def for_admin(s: EmailSettings) -> EmailSettings:
    """The same mail server, but only to the admin."""
    return replace(s, recipients=())


def alert_email(s: EmailSettings, problems: list[str], test: bool = False) -> EmailMessage:
    n = len(problems)
    subject = "Service Uploader: " + ("something needs you" if n == 1 else f"{n} things need you")
    body = "\n\n".join(f"* {p}" for p in problems)
    body += "\n\nThe dashboard's Overview and System pages have the details. Each problem is emailed once."
    return _message(s, ("[Test] " if test else "") + subject, body)


def upload_email(s: EmailSettings, rec: dict, recorded_at: datetime | None) -> EmailMessage:
    """The email for a recording's state record, once it has a video."""
    replaced = rec.get("replaced") or []
    return compose(
        s,
        title=rec.get("title") or "The service",
        video_id=rec["video_id"],
        recorded_at=recorded_at,
        replaces=replaced[-1].get("video_id") if replaced else None,
    )
