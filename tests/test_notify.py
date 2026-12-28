"""Emailing the link after an upload: settings, the message, the pipeline and the dashboard."""

from __future__ import annotations

import json
import os
import smtplib
import urllib.request
from datetime import datetime
from typing import ClassVar
from urllib.parse import quote, urlencode

import pytest

from service_upload import notify, web
from service_upload.notify import EmailError, EmailSettings
from service_upload.pipeline import email_again, run_once
from tests.test_pipeline import SUNDAY, Harness
from tests.test_web import Client

READY = EmailSettings(
    enabled=True,
    recipients=("me@example.com", "office@church.org"),
    sender="Uploader <me@example.com>",
    smtp_host="smtp.example.com",
    username="me@example.com",
    password="app-pass",
)


class FakeSMTP:
    sent: ClassVar[list] = []
    fail: ClassVar[Exception | None] = None

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port, self.calls = host, port, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self, context=None):
        self.calls.append("starttls")

    def login(self, user, password):
        self.calls.append(("login", user, password))
        if FakeSMTP.fail:
            raise FakeSMTP.fail

    def send_message(self, msg):
        FakeSMTP.sent.append((self, msg))


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail = [], None
    monkeypatch.setattr(notify, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


# --- the message --------------------------------------------------------------


def test_default_email_asks_for_the_eblast():
    msg = notify.compose(READY, title="Sunday Service – May 3, 2026", video_id="abc123")
    body = msg.get_content()
    assert msg["Subject"] == "New on YouTube: Sunday Service – May 3, 2026"
    assert msg["To"] == "me@example.com, office@church.org"
    assert "https://youtu.be/abc123" in body and "eblast" in body
    assert "replaces" not in body


def test_custom_wording_and_reupload_note():
    s = EmailSettings(**{**READY.__dict__, "subject": "Video for {iso_date}", "body": "Link: {link} ({long_date})"})
    rec = {"title": "T", "video_id": "new1", "replaced": [{"video_id": "old1"}]}
    msg = notify.upload_email(s, rec, datetime(2026, 5, 3, 10, 15))
    assert msg["Subject"] == "Video for 2026-05-03"
    body = msg.get_content()
    assert body.startswith("Link: https://youtu.be/new1 (May 3, 2026)")
    assert "replaces the link sent earlier (https://youtu.be/old1)" in body


# --- settings -----------------------------------------------------------------


def test_settings_from_the_form(tmp_path):
    form = {
        "enabled": "1",
        "recipients": "me@example.com\r\nOffice <office@church.org>, me@example.com",
        "sender": "me@example.com",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": "587",
        "security": "starttls",
        "username": "me@example.com",
        "password": "",
        "subject": notify.DEFAULT_SUBJECT,
        "body": notify.DEFAULT_BODY.replace("\n", "\r\n"),
    }
    s = notify.from_form(form, EmailSettings(password="kept"))
    assert s.recipients == ("me@example.com", "office@church.org")
    assert s.password == "kept"  # blank keeps the saved one
    assert s.subject == "" and s.body == ""  # the defaults are stored as blank
    assert s.ready
    assert notify.from_form({**form, "password": "new"}, s).password == "new"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"recipients": "not-an-address"}, "doesn't look like an email"),
        ({"smtp_port": "abc"}, "port"),
        ({"security": "rot13"}, "security"),
        ({"body": "Hi {name}"}, "{field}"),
    ],
)
def test_bad_settings_refused(change, says):
    with pytest.raises(EmailError, match=says.replace("{", r"\{").replace("}", r"\}")):
        notify.from_form({"recipients": "a@b.org", **change}, EmailSettings())


def test_saved_privately_and_read_back(tmp_path):
    cfg = Harness(tmp_path).cfg
    assert notify.load(cfg) == EmailSettings()  # nothing saved: off
    notify.save(cfg, READY)
    assert notify.load(cfg) == READY
    if os.name == "posix":
        assert notify.settings_file(cfg).stat().st_mode & 0o777 == 0o600
    notify.settings_file(cfg).write_text("not json")
    assert notify.load(cfg) == EmailSettings()


# --- sending ------------------------------------------------------------------


def test_send_signs_in_over_starttls(smtp):
    notify.send(READY, notify.compose(READY, title="T", video_id="v"))
    ((server, _),) = smtp.sent
    assert (server.host, server.port) == ("smtp.example.com", 587)
    assert server.calls == ["starttls", ("login", "me@example.com", "app-pass")]


def test_refused_sign_in_says_so(smtp):
    smtp.fail = smtplib.SMTPAuthenticationError(535, b"bad")
    with pytest.raises(EmailError, match="app password"):
        notify.send(READY, notify.compose(READY, title="T", video_id="v"))


def test_incomplete_settings_not_sent(smtp):
    with pytest.raises(EmailError, match="mail server"):
        notify.send(EmailSettings(enabled=True, recipients=("a@b.org",), sender="a@b.org"), None)
    assert not smtp.sent


# --- the pipeline -------------------------------------------------------------


def uploaded(h: Harness, sent: list, fail: Exception | None = None):
    def send(settings, msg):
        if fail:
            raise fail
        sent.append(msg)

    deps = h.deps
    deps.send_email = send
    h.add(SUNDAY)
    run_once(h.cfg, deps)
    return {o.name: o for o in run_once(h.cfg, deps)}


def test_upload_emails_the_link_once(tmp_path):
    h, sent = Harness(tmp_path), []
    notify.save(h.cfg, READY)
    out = uploaded(h, sent)
    assert out[SUNDAY].status == "done"
    (msg,) = sent
    assert "https://youtu.be/vid1" in msg.get_content() and "Sunday Service" in msg["Subject"]
    rec = h.state(SUNDAY)
    assert rec["emailed_video"] == "vid1" and rec["emailed_to"] == list(READY.recipients)
    deps = h.deps
    deps.send_email = lambda s, m: sent.append(m)
    run_once(h.cfg, deps)
    assert len(sent) == 1  # never twice for the same video


def test_no_email_when_off(tmp_path):
    h, sent = Harness(tmp_path), []
    assert uploaded(h, sent)[SUNDAY].status == "done"
    assert not sent and "emailed_video" not in h.state(SUNDAY)


def test_failed_email_does_not_stop_the_upload_finishing(tmp_path):
    h, sent = Harness(tmp_path), []
    notify.save(h.cfg, READY)
    out = uploaded(h, sent, fail=EmailError("server down"))
    assert out[SUNDAY].status == "done" and not out[SUNDAY].error
    rec = h.state(SUNDAY)
    assert rec["stage"] == "done" and rec["email_error"] == "server down" and "emailed_video" not in rec


def test_send_again(tmp_path, smtp):
    h, sent = Harness(tmp_path), []
    uploaded(h, sent)  # email was off
    with pytest.raises(ValueError, match="turned off"):
        email_again(h.cfg, SUNDAY)
    notify.save(h.cfg, READY)
    assert email_again(h.cfg, SUNDAY) == list(READY.recipients)
    assert len(smtp.sent) == 1 and h.state(SUNDAY)["emailed_video"] == "vid1"
    with pytest.raises(ValueError, match="isn't on YouTube"):
        email_again(h.cfg, "2026-05-10 10-14-00.mp4")


# --- the dashboard ------------------------------------------------------------


FORM = {
    "enabled": "1",
    "recipients": "me@example.com\noffice@church.org",
    "sender": "me@example.com",
    "smtp_host": "smtp.example.com",
    "smtp_port": "587",
    "security": "starttls",
    "username": "me@example.com",
    "password": "app-pass",
    "subject": notify.DEFAULT_SUBJECT,
    "body": notify.DEFAULT_BODY,
}


@pytest.fixture
def done(tmp_path):
    h, sent = Harness(tmp_path), []
    uploaded(h, sent)
    return h


def post(c, path, form):
    req = urllib.request.Request(c.base + path, data=urlencode(form).encode(), method="POST")
    req.add_header("Accept", "application/json")
    req.add_header("Origin", c.base)
    req.add_header("Authorization", "Basic eDpzM2NyZXQ=")  # x:s3cret
    with urllib.request.urlopen(req) as r:
        return json.loads(r.read())


def test_set_up_from_the_system_page(done, smtp):
    c = Client(done.cfg, password="s3cret")
    try:
        _, page = c.get("/system", auth="s3cret")
        assert "Email when a service is uploaded" in page and "action='/email'" in page
        r = post(c, "/email", {**FORM, "do": "save"})
        assert r["ok"] and "after each upload" in r["msg"], r
        assert notify.load(done.cfg).password == "app-pass"
        _, page = c.get("/system", auth="s3cret")
        assert "app-pass" not in page and "office@church.org" in page and "Leave blank to keep it" in page

        r = post(c, "/email", {**FORM, "password": "", "do": "test"})
        assert r["ok"] and "test sent" in r["msg"], r
        ((_, msg),) = smtp.sent
        assert msg["Subject"].startswith("[Test] ") and "https://youtu.be/vid1" in msg.get_content()
        assert notify.load(done.cfg).password == "app-pass"

        r = post(c, "/email", {**FORM, "recipients": "nope"})
        assert not r["ok"] and "Not saved" in r["err"]
    finally:
        c.close()


def test_email_settings_need_a_dashboard_password(done):
    c = Client(done.cfg)
    try:
        _, page = c.get("/system")
        assert "Setting up email is off" in page and "action='/email'" not in page
        _, r = c.post("/email", FORM)
        assert not r["ok"] and "WEB_PASSWORD" in r["err"]
        assert notify.load(done.cfg) == EmailSettings()
    finally:
        c.close()


def test_send_again_from_the_recording_page(done, smtp):
    c = Client(done.cfg)
    url = "/recording?" + urlencode({"name": SUNDAY}, quote_via=quote)
    try:
        _, page = c.get(url)
        assert "Email was off" in page and "Set up email" in page
        notify.save(done.cfg, READY)
        _, page = c.get(url)
        assert "action='/email-again'" in page
        _, r = c.post("/email-again", {"name": SUNDAY})
        assert r["ok"] and "office@church.org" in r["msg"], r
        _, page = c.get(url)
        assert "Send again" in page and "emailed" in page  # in the history too
    finally:
        c.close()


def test_failed_email_shown_on_the_recording(tmp_path):
    h, sent = Harness(tmp_path), []
    notify.save(h.cfg, READY)
    uploaded(h, sent, fail=EmailError("server down"))
    app = web.App(h.cfg)
    page = app.recording_page(SUNDAY, {})
    assert "not sent" in page and "server down" in page and "Send now" in page


# --- the admin and the distribution list ----------------------------------------

LIST = EmailSettings(**{**READY.__dict__, "recipients": ("office@church.org",), "admin": "me@example.com"})


def test_the_admin_is_copied_on_what_the_list_gets(tmp_path):
    h, sent = Harness(tmp_path), []
    notify.save(h.cfg, LIST)
    uploaded(h, sent)
    (msg,) = sent
    assert msg["To"] == "office@church.org" and msg["Cc"] == "me@example.com"
    assert h.state(SUNDAY)["emailed_to"] == ["office@church.org", "me@example.com"]


def test_an_admin_already_on_the_list_gets_one_copy():
    s = EmailSettings(**{**LIST.__dict__, "recipients": ("Me@example.com", "office@church.org")})
    msg = notify.compose(s, title="T", video_id="v")
    assert msg["Cc"] is None and s.everyone == s.recipients


def test_with_no_list_the_admin_still_gets_the_link():
    s = EmailSettings(**{**LIST.__dict__, "recipients": ()})
    msg = notify.compose(s, title="T", video_id="v")
    assert msg["To"] == "me@example.com" and msg["Cc"] is None and s.ready


def test_only_one_admin():
    with pytest.raises(EmailError, match="single address"):
        notify.from_form({"admin": "a@b.org, c@d.org"}, EmailSettings())


def test_a_partly_refused_email_is_an_error(smtp, monkeypatch):
    monkeypatch.setattr(smtp, "send_message", lambda self, msg: {"office@church.org": (550, b"no such user")})
    with pytest.raises(EmailError, match=r"refused office@church\.org; everyone else"):
        notify.send(LIST, notify.compose(LIST, title="T", video_id="v"))
